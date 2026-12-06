from __future__ import annotations

import asyncio
import os
from datetime import timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from .applications import DeliveryUncertain, route_for, submit, validate_route
from .config import Workspace
from .documents import MissingInformation, input_fingerprint, prepare_packet
from .matching import match_job
from .models import Job, Packet, utcnow
from .network import tls_context
from .sources import Fetcher, fetch_source
from .store import TERMINAL, Store
from .tailoring import Planner


class Engine:
    def __init__(self, workspace: Workspace, store: Store):
        self.workspace = workspace
        self.store = store
        self.lock = asyncio.Lock()

    def live_issues(self) -> list[str]:
        issues = self.workspace.profile().readiness(self.workspace.config.applications.require_phone)
        if not self.workspace.config.search.roles:
            issues.append("search.roles is empty")
        if os.environ.get("JOBBOT_LIVE") != "1":
            issues.append("JOBBOT_LIVE=1 is not set in the process environment")
        if self.workspace.config.applications.mode == "dry_run":
            issues.append("applications.mode is dry_run")
        if self.store.setting("paused") == "1":
            issues.append("applications are paused")
        return issues

    async def scan(self) -> dict[str, int]:
        async with self.lock:
            workspace = self.workspace
            config = workspace.config
            async with httpx.AsyncClient(timeout=30, follow_redirects=False, verify=tls_context()) as client:
                fetcher = Fetcher(client)
                planner = Planner(config.ai, client)
                for source in config.sources:
                    if not source.enabled:
                        continue
                    try:
                        jobs = await fetch_source(source, fetcher)
                        # Persist ALL discovered offers. Work limits must not starve later pages.
                        for job in jobs:
                            self.store.add(job)
                    except Exception as exc:
                        # Do not put token-bearing HTTP exception URLs in notifications.
                        self.store.event(f"Source '{source.name}' could not be read ({type(exc).__name__}). "
                                         "Check its URL, robots rules, and connectivity.")
                rows = self.store.list(["new", "needs_input", "filtered", "prepared", "dry_run"],
                                       limit=100000)
                # Always process unseen offers ahead of already filtered offers.
                rows = sorted(rows, key=lambda r: r["status"] != "new")
                for row in rows[:config.bot.max_jobs_per_scan]:
                    if row["status"] in {"prepared", "dry_run"} and row["packet"]:
                        if config.applications.mode == "auto" and not self.live_issues():
                            if row["status"] == "dry_run":
                                self.store.transition(row["id"], "prepared", "Ready for automatic submission")
                            await self._apply(row["id"])
                        continue
                    await self._prepare(row["id"], planner)
            return self.store.summary()

    async def _prepare(self, job_id: str, planner: Planner):
        row = self.store.get(job_id)
        if not row or row["status"] in TERMINAL:
            return
        workspace = self.workspace
        profile = workspace.profile()
        job = Job.model_validate_json(row["payload"])
        match = match_job(job, profile, workspace.config.search)
        if not match.eligible:
            self.store.transition(job_id, "filtered", "; ".join(match.reasons), score=match.score)
            return
        try:
            issues = profile.readiness(workspace.config.applications.require_phone)
            if issues:
                raise MissingInformation("; ".join(issues))
            plan = await planner.plan(job, profile, workspace.manifest())
            packet = await asyncio.to_thread(prepare_packet, workspace, job_id, job, profile,
                                             workspace.manifest(), plan)
            status = "dry_run" if workspace.config.applications.mode == "dry_run" else "prepared"
            reason = f"Match {match.score:.0%}. " + "; ".join(match.reasons)
            if packet.warnings:
                reason += "\n" + "\n".join(packet.warnings)
            self.store.transition(job_id, status, reason, packet=packet, score=match.score)
            if workspace.config.applications.mode == "auto" and not self.live_issues():
                await self._apply(job_id)
        except MissingInformation as exc:
            self.store.transition(job_id, "needs_input", str(exc), score=match.score)
        except Exception as exc:
            self.store.transition(job_id, "needs_input", f"Preparation failed ({type(exc).__name__}); "
                                  "check configuration, AI credentials, and LaTeX dependencies.", score=match.score)

    async def prepare(self, job_id: str):
        async with self.lock:
            row = self.store.get(job_id)
            if not row:
                raise ValueError("Unknown job ID")
            if row["status"] in TERMINAL:
                raise ValueError(f"Cannot retry a {row['status']} application; reconcile uncertain results first")
            async with httpx.AsyncClient(timeout=30, verify=tls_context()) as client:
                await self._prepare(job_id, Planner(self.workspace.config.ai, client))

    async def apply(self, job_id: str):
        async with self.lock:
            return await self._apply(job_id)

    async def _apply(self, job_id: str) -> str:
        issues = self.live_issues()
        if issues:
            return "Submission blocked: " + "; ".join(issues)
        row = self.store.get(job_id)
        if not row or row["status"] != "prepared" or not row["packet"]:
            return "Only a prepared application can be submitted"
        job = Job.model_validate_json(row["payload"])
        profile = self.workspace.profile()
        packet = Packet.model_validate_json(row["packet"])
        try:
            if not match_job(job, profile, self.workspace.config.search).eligible:
                raise MissingInformation("Offer no longer passes current search filters or has expired")
            original_hash = (Path(packet.directory) / "inputs.sha256").read_text(encoding="utf-8")
            if input_fingerprint(self.workspace, profile) != original_hash:
                raise MissingInformation("Profile changed or document settings changed after preparation; "
                                         "run /retry ID to regenerate documents")
            route = route_for(job, self.workspace.config.routes)
            if route is None:
                raise MissingInformation("No application route configured for this employer. "
                                         "Add an email/browser route or apply manually.")
            validate_route(route, profile, job, packet)
        except (ValueError, OSError) as exc:
            self.store.transition(job_id, "needs_input", str(exc), packet=packet)
            return str(exc)
        zone = ZoneInfo(self.workspace.config.bot.timezone)
        day_start = utcnow().astimezone(zone).replace(hour=0, minute=0, second=0, microsecond=0)
        if not self.store.claim(job_id, self.workspace.config.bot.max_applications_per_day,
                                day_start.astimezone(timezone.utc).isoformat()):
            return "Daily application limit reached, or another process already claimed this application"
        try:
            receipt = await submit(route, job, profile, packet)
        except DeliveryUncertain as exc:
            self.store.transition(job_id, "delivery_uncertain", str(exc), packet=packet)
            return str(exc)
        except MissingInformation as exc:
            detail = str(exc)
            self.store.transition(job_id, "needs_input", f"Submission stopped before completion: {detail}",
                                  packet=packet)
            return detail
        except Exception as exc:
            detail = f"Unexpected submission error ({type(exc).__name__}); check externally before retrying"
            self.store.transition(job_id, "delivery_uncertain", detail, packet=packet)
            return detail
        self.store.transition(job_id, "submitted", receipt, packet=packet, receipt=receipt)
        return receipt

