from __future__ import annotations

import asyncio
import json
import os
from datetime import timezone
from pathlib import Path
from zoneinfo import ZoneInfo
from urllib.parse import urlsplit

import httpx

from .ai import ProviderError
from .applications import DeliveryUncertain, RequiredAnswer, RequiredUpload, preflight, route_for, submit, validate_route
from .careers import bmw, company_listings, personio, siemens
from .config import Route, Workspace
from .employer import PORTAL_HOSTS, discover_employer, employer_url, hosted_url
from .documents import MissingInformation, input_fingerprint, prepare_packet
from .linkedin import LinkedInSearchError, discover_linkedin
from .matching import match_job
from .models import InputRequest, Job, Packet, utcnow
from .network import tls_context
from .sources import Fetcher, extra_city_searches, fetch_source
from .store import TERMINAL, Store
from .tailoring import Planner


class Engine:
    def __init__(self, workspace: Workspace, store: Store):
        self.workspace = workspace
        self.store = store
        # A long search may overlap a Telegram retry. Serialize application work one job at a time.
        self.scan_lock = asyncio.Lock()
        self.lock = asyncio.Lock()

    def live_issues(self) -> list[str]:
        if self.store.setting("setup_draft") or not self.workspace.path(self.workspace.config.paths.profile).exists():
            return ["finish profile setup in Telegram"]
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

    def application_profile(self, job_id: str):
        profile = self.workspace.profile()
        profile.answers.update(json.loads(self.store.setting(f"answers:{job_id}", "{}")))
        return profile

    def manual(self, job_id, reason, score, packet=None):
        job = Job.model_validate_json(self.store.get(job_id)["payload"])
        if urlsplit(job.apply_url or job.url).hostname in PORTAL_HOSTS:
            reason += f" Open it on this computer with /assist {job_id}."
        message = (f"{reason}\nNo application was sent. Get documents with /documents {job_id}. "
                   f"If you have a public form, use /form {job_id} URL. "
                   f"After applying yourself, record it with /applied {job_id}.")
        self.store.transition(job_id, "manual", message, packet=packet, score=score)
        return message

    async def manual_documents(self, job_id):
        """Only draft a manual packet on request. Never pass it to the submission path."""
        async with self.lock:
            row = self.store.get(job_id)
            if not row or row["status"] != "manual" or row["packet"]:
                return
            workspace = self.workspace
            profile = self.application_profile(job_id)
            job = Job.model_validate_json(row["payload"])
            manifest = workspace.manifest()
            async with httpx.AsyncClient(verify=tls_context()) as client:
                planner = Planner(workspace.config.ai, client, self.store.writing_feedback())
                plan = await planner.plan(job, profile, manifest, manual=True)
            packet = await asyncio.to_thread(prepare_packet, workspace, job_id, job, profile, manifest, plan,
                                             manual=True)
            self.store.db.execute("UPDATE jobs SET packet=? WHERE id=? AND status='manual' AND updated_at=?",
                                  (packet.model_dump_json(), job_id, row["updated_at"]))

    async def find_target(self, job_id, job, client):
        supplied = self.store.setting(f"employer_url:{job_id}")
        if supplied:
            return hosted_url(supplied) or employer_url(supplied)
        if urlsplit(job.apply_url or job.url).hostname in PORTAL_HOSTS:
            return ""
        return await discover_employer(job, client)

    async def scan(self) -> dict[str, int]:
        async with self.scan_lock:
            if self.store.setting("setup_draft"):
                return self.store.summary()
            workspace = self.workspace
            config = workspace.config
            async with httpx.AsyncClient(timeout=30, follow_redirects=False, verify=tls_context()) as client:
                fetcher = Fetcher(client)
                planner = Planner(config.ai, client, self.store.writing_feedback())
                cycle = int(self.store.setting("city_role_cycle", "0"))
                extra = extra_city_searches(config.sources, config.search.roles, cycle)
                for source in [*config.sources, *extra]:
                    if self.store.setting("setup_draft") or workspace.config is not config:
                        return self.store.summary()
                    if not source.enabled:
                        continue
                    try:
                        if source.kind == "linkedin":
                            await discover_linkedin(source, config.search, self.store, client, write_lock=self.lock)
                            continue
                        if source.kind in {"bmw", "siemens"}:
                            reader = bmw if source.kind == "bmw" else siemens
                            jobs = await reader(source, fetcher, config.search, cycle)
                        elif source.kind in {"mtu", "allianz", "sap"}:
                            jobs = await company_listings(source, fetcher, config.search, cycle)
                        elif source.kind == "personio":
                            jobs = await personio(source, fetcher)
                        else:
                            jobs = await fetch_source(source, fetcher)
                        # Persist ALL discovered offers. Work limits must not starve later pages.
                        async with self.lock:
                            for job in jobs:
                                self.store.add(job)
                    except LinkedInSearchError as exc:
                        self.store.event(str(exc))
                    except Exception as exc:
                        # Do not put token-bearing HTTP exception URLs in notifications.
                        self.store.event(f"Source '{source.name}' could not be read ({type(exc).__name__}). "
                                         "Check its URL, robots rules, and connectivity.")
                if self.store.setting("setup_draft") or workspace.config is not config:
                    return self.store.summary()
                self.store.set_setting("city_role_cycle", str(cycle + 1))
                rows = self.store.list(["new", "filtered", "prepared", "dry_run"],
                                       limit=100000)
                # Always process unseen offers ahead of already filtered offers.
                rows = sorted(rows, key=lambda r: r["status"] != "new")
                if config.search.prioritize_roles:
                    profile = workspace.profile()
                    filtered, excluded = [], set()

                    def priority(row):
                        job = Job.model_validate_json(row["payload"])
                        match = match_job(job, profile, config.search)
                        if not match.eligible and row["status"] in {"new", "filtered"}:
                            excluded.add(row["id"])
                            reason = "; ".join(match.reasons)
                            if row["status"] == "new" or reason != row["reason"] or match.score != row["score"]:
                                filtered.append((reason, match.score, row["id"], row["updated_at"], row["status"]))
                        direct = config.applications.adaptive_forms and bool(hosted_url(job.apply_url or job.url))
                        return (not match.eligible, not direct, -match.score, row["status"] == "filtered")
                    # Already prepared previews need no work outside auto mode.
                    rows = [r for r in rows if r["status"] not in {"dry_run", "prepared"}
                            or config.applications.mode == "auto"]
                    rows = await asyncio.to_thread(sorted, rows, key=priority)
                    # Ranking has already screened every listing. Count only candidates
                    # requiring further work against the preparation budget.
                    async with self.lock:
                        if self.store.setting("setup_draft") or workspace.config is not config:
                            return self.store.summary()
                        if workspace.profile() == profile:
                            with self.store.transaction():
                                self.store.db.executemany(
                                    "UPDATE jobs SET status='filtered',reason=?,score=? "
                                    "WHERE id=? AND updated_at=? AND status=?", filtered)
                            rows = [r for r in rows if r["id"] not in excluded]
                for row in rows[:config.bot.max_jobs_per_scan]:
                    async with self.lock:
                        if self.store.setting("setup_draft") or workspace.config is not config:
                            break
                        if self.store.get(row["id"])["updated_at"] != row["updated_at"]:
                            continue
                        if row["status"] in {"prepared", "dry_run"} and row["packet"]:
                            if config.applications.mode == "auto" and not self.live_issues():
                                if row["status"] == "dry_run":
                                    self.store.transition(row["id"], "prepared", "Ready for automatic submission")
                                await self._apply(row["id"])
                            continue
                        if planner.config.enabled and planner.calls >= planner.config.max_calls_per_scan:
                            break
                        await self._prepare(row["id"], planner)
            return self.store.summary()

    async def _prepare(self, job_id: str, planner: Planner):
        row = self.store.get(job_id)
        if not row or row["status"] in TERMINAL:
            return
        workspace = self.workspace
        profile = self.application_profile(job_id)
        job = Job.model_validate_json(row["payload"])
        match = match_job(job, profile, workspace.config.search)
        if not match.eligible:
            self.store.transition(job_id, "filtered", "; ".join(match.reasons), score=match.score)
            return
        try:
            issues = profile.readiness(workspace.config.applications.require_phone)
            if issues:
                raise MissingInformation("; ".join(issues))
            settings = workspace.config.applications
            route = route_for(job, workspace.config.routes, settings.greenhouse_forms and not settings.adaptive_forms)
            if settings.adaptive_forms and settings.mode != "dry_run" and not route:
                try:
                    target = await self.find_target(job_id, job, planner.client)
                    if not target:
                        reason = ("Complete Easy Apply in LinkedIn." if job.easy_apply else
                                  "Use the employer’s candidate portal." if
                                  urlsplit(job.apply_url or job.url).hostname in PORTAL_HOSTS else
                                  "No unique supported public application form found.")
                        self.manual(job_id, reason, match.score)
                        return
                    self.store.bind_form(job_id, target)
                    if settings.mode == "auto" and not self.live_issues() and not (
                        row["packet"] and row["input_request"] and self.store.setting(f"resolved_url:{job_id}") == target
                    ):
                        requested = await preflight(job.model_copy(update={"apply_url": target}))
                        if requested:
                            key = f"required_uploads:{job_id}"
                            required = set(json.loads(self.store.setting(key, "[]")))
                            self.store.set_setting(key, json.dumps(sorted(required | requested)))
                    self.store.set_setting(f"resolved_url:{job_id}", target)
                except ValueError as exc:
                    self.manual(job_id, str(exc).replace("/retry ID", f"/retry {job_id}"), match.score)
                    return
            if row["packet"] and row["input_request"]:
                request = InputRequest.model_validate_json(row["input_request"])
                if request.reference.startswith("answers.form_"):
                    # The answer affects only the form. Reuse the approved document version.
                    packet = Packet.model_validate_json(row["packet"])
                    digest = Path(packet.directory) / "inputs.sha256"
                    if digest.is_file() and digest.read_text() == input_fingerprint(workspace, profile):
                        packet.verify()
                        self.store.transition(job_id, "prepared", "Form answer saved.", packet=packet)
                        if workspace.config.applications.mode == "auto" and not self.live_issues():
                            await self._apply(job_id)
                        return
            plan = await planner.plan(job, profile, workspace.manifest())
            questions = [item.strip() for item in plan.missing_information if item.strip()]
            if questions:
                self.store.transition(job_id, "needs_input", "; ".join(questions), score=match.score,
                                      request=InputRequest(kind="question", question=questions[0]))
                return
            required = set(json.loads(self.store.setting(f"required_uploads:{job_id}", "[]")))
            if route and route.kind == "browser":
                required.update(route.files.values())
            plan.required_document_kinds = sorted((set(plan.required_document_kinds) | required)
                                                  - {"cv", "motivation_letter"})
            packet = await asyncio.to_thread(prepare_packet, workspace, job_id, job, profile,
                                             workspace.manifest(), plan)
            if self.store.get(job_id)["status"] in TERMINAL:
                return
            status = "dry_run" if workspace.config.applications.mode == "dry_run" else "prepared"
            reason = f"Match {match.score:.0%}. " + "; ".join(match.reasons)
            if packet.warnings:
                reason += "\n" + "\n".join(packet.warnings)
            self.store.transition(job_id, status, reason, packet=packet, score=match.score)
            if workspace.config.applications.mode == "auto" and not self.live_issues():
                await self._apply(job_id)
        except (MissingInformation, ProviderError) as exc:
            self.store.transition(job_id, "needs_input", str(exc).replace("/attach JOB_ID ", f"/attach {job_id} "), score=match.score)
        except Exception as exc:
            self.store.transition(job_id, "needs_input", f"Preparation failed ({type(exc).__name__}); "
                                  "check configuration, AI credentials, and LaTeX dependencies.", score=match.score)

    async def prepare(self, job_id: str, *, expected_version: str | None = None):
        async with self.lock:
            row = self.store.get(job_id)
            if not row:
                raise ValueError("Unknown job ID")
            if expected_version and (row["status"] != "needs_input" or row["updated_at"] != expected_version
                                     or row["deferred"]):
                return
            if self.store.setting("setup_draft"):
                raise ValueError("Finish or cancel setup before retrying an application.")
            if row["status"] in TERMINAL:
                raise ValueError(f"Cannot retry a {row['status']} application; reconcile uncertain results first")
            async with httpx.AsyncClient(timeout=30, verify=tls_context()) as client:
                await self._prepare(job_id, Planner(self.workspace.config.ai, client, self.store.writing_feedback()))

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
        profile = self.application_profile(job_id)
        packet = Packet.model_validate_json(row["packet"])
        try:
            match = match_job(job, profile, self.workspace.config.search)
            if not match.eligible:
                reason = "Offer no longer matches. " + "; ".join(match.reasons)
                self.store.transition(job_id, "filtered", reason, score=match.score)
                return reason
            original_hash = (Path(packet.directory) / "inputs.sha256").read_text(encoding="utf-8")
            if input_fingerprint(self.workspace, profile) != original_hash:
                raise MissingInformation("Profile changed or document settings changed after preparation; "
                                         "run /retry ID to regenerate documents")
            settings = self.workspace.config.applications
            route = route_for(job, self.workspace.config.routes, settings.greenhouse_forms and not settings.adaptive_forms)
            if route is None and settings.adaptive_forms:
                target = self.store.setting(f"resolved_url:{job_id}")
                if not target:
                    async with httpx.AsyncClient(verify=tls_context()) as client:
                        target = await self.find_target(job_id, job, client)
                if not target:
                    return self.manual(job_id, "No unique supported public form found.", match.score, packet)
                self.store.bind_form(job_id, target)
                job = job.model_copy(update={"apply_url": target})
                route = Route(name="Employer application", kind="browser", host=urlsplit(target).hostname,
                              enabled=True, adaptive=True, match_document_labels=True,
                              success_selector="text=/(thank you|thanks) for (applying|your application)|"
                              "your application (has been |was )?(successfully )?(received|submitted|sent)|"
                              "we( have|['’]ve)? received your application|"
                              "vielen dank (für|fuer) (deine|ihre) bewerbung/i")
            if route is None:
                raise MissingInformation("No application route configured for this employer. "
                                         "Add an email/browser route or apply manually.")
            validate_route(route, profile, job, packet)
        except RequiredAnswer as exc:
            self.store.transition(job_id, "needs_input", str(exc), packet=packet, request=exc.request)
            return str(exc)
        except (ValueError, OSError) as exc:
            self.store.transition(job_id, "needs_input", str(exc), packet=packet)
            return str(exc)
        zone = ZoneInfo(self.workspace.config.bot.timezone)
        day_start = utcnow().astimezone(zone).replace(hour=0, minute=0, second=0, microsecond=0)
        if not self.store.claim(job_id, self.workspace.config.bot.max_applications_per_day,
                                day_start.astimezone(timezone.utc).isoformat()):
            return "Daily application limit reached, or another process already claimed this application"
        try:
            if route.adaptive:
                receipt = await submit(route, job, profile, packet, ai=self.workspace.config.ai,
                                       live_issues=self.live_issues)
            else:
                receipt = await submit(route, job, profile, packet)
        except RequiredAnswer as exc:
            self.store.transition(job_id, "needs_input", str(exc), packet=packet, request=exc.request)
            return str(exc)
        except RequiredUpload as exc:
            key = f"required_uploads:{job_id}"
            required = set(json.loads(self.store.setting(key, "[]")))
            required.add(exc.kind)
            self.store.set_setting(key, json.dumps(sorted(required)))
            doc = next((doc for doc in self.workspace.manifest().documents if doc.kind == exc.kind
                        and doc.enabled and self.workspace.path(doc.path).is_file()), None)
            if doc:
                # The next scan rebuilds the packet with the catalogued file.
                self.store.transition(job_id, "new", f"Preparing the newly requested {exc.kind}")
            else:
                self.store.transition(job_id, "needs_input",
                    f"The employer form requires {exc.kind}. Upload it with caption /attach {job_id} {exc.kind}")
            return self.store.get(job_id)["reason"]
        except DeliveryUncertain as exc:
            self.store.transition(job_id, "delivery_uncertain", str(exc), packet=packet)
            return str(exc)
        except MissingInformation as exc:
            detail = str(exc)
            if settings.adaptive_forms and route.kind == "browser":
                return self.manual(job_id, detail, row["score"], packet)
            self.store.transition(job_id, "needs_input", f"Submission stopped before completion: {detail}",
                                  packet=packet)
            return detail
        except Exception as exc:
            detail = f"Unexpected submission error ({type(exc).__name__}); check externally before retrying"
            self.store.transition(job_id, "delivery_uncertain", detail, packet=packet)
            return detail
        self.store.transition(job_id, "submitted", receipt, packet=packet, receipt=receipt)
        return receipt

