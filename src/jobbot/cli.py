from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import shutil
import sys
from contextlib import contextmanager
from pathlib import Path

from .ai import find_codex
from .config import Workspace
from .engine import Engine
from .models import Job, Profile, utcnow
from .store import Store
from .telegram import run_bot


@contextmanager
def process_lock(path: Path):
    """One process owns the workspace, including crash recovery and manual commands."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        if path.stat().st_size == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise ValueError("Another JobBot process is using this workspace. Use Telegram while it is running.") from None
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def doctor(workspace: Workspace) -> dict:
    profile = workspace.profile()
    workspace.manifest()
    workspace.path(workspace.config.paths.cv_template).read_text(encoding="utf-8")
    return {
        "workspace": str(workspace.root),
        "region": workspace.config.search.regions,
        "mode": workspace.config.applications.mode,
        "live_environment_enabled": os.environ.get("JOBBOT_LIVE") == "1",
        "telegram_token_configured": bool(os.environ.get("TELEGRAM_BOT_TOKEN")),
        "telegram_chat_configured": bool(os.environ.get("TELEGRAM_CHAT_ID")),
        "linkedin_discovery": workspace.linkedin_status(),
        "ai_enabled": workspace.config.ai.enabled,
        "ai_provider": workspace.config.ai.provider if workspace.config.ai.enabled else "offline",
        "codex_cli": find_codex(),
        "ai_key_configured": bool(os.environ.get("OPENAI_API_KEY")),
        "latex_compiler": shutil.which("pdflatex") or shutil.which("tectonic"),
        "pdf_engine": workspace.config.applications.pdf_engine,
        "verified_facts": sum(f.verified for f in profile.facts),
        "setup_needed": workspace.readiness(),
    }


async def demo(workspace: Workspace) -> Path:
    root = workspace.path(workspace.config.paths.output) / ("demo-" + utcnow().strftime("%Y%m%dT%H%M%S%f"))
    root.mkdir(parents=True)
    (root / "config.toml").write_text('''[paths]
profile = "profile.json"
documents = "documents.json"
cv_template = "cv/base.tex"
database = "data/demo.sqlite3"
output = "packets"
[search]
roles = ["Software Engineer"]
regions = ["Zurich", "Zürich"]
keywords = ["Python", "SQL"]
[applications]
mode = "dry_run"
pdf_engine = "reportlab"
''', encoding="utf-8")
    (root / "cv").mkdir()
    shutil.copyfile(workspace.path(workspace.config.paths.cv_template), root / "cv/base.tex")
    (root / "documents.json").write_text('{"documents": []}', encoding="utf-8")
    profile = Profile.model_validate({
        "is_placeholder": False, "full_name": "DEMO CANDIDATE (fictional)",
        "email": "demo@example.invalid", "city": "Zurich", "facts": [
            {"id": "demo_python", "category": "Demo projects", "verified": True,
             "text": "DEMO ONLY: Built a small Python application with a SQL database.", "tags": ["Python", "SQL"]},
            {"id": "demo_education", "category": "Demo education", "verified": True,
             "text": "DEMO ONLY: Example degree entry; replace with verified education.", "tags": []},
        ],
    })
    (root / "profile.json").write_text(profile.model_dump_json(indent=2), encoding="utf-8")
    isolated = Workspace(root / "config.toml")
    store = Store(isolated.path(isolated.config.paths.database))
    try:
        job = Job(source="offline-demo", title="Software Engineer — Python", company="Fictional Demo Company",
                  location="Zürich, Switzerland", url="https://careers.example.com/demo-software-engineer",
                  description="DEMO ONLY: Build Python services and SQL queries. Please include a CV and cover letter.")
        job_id = store.add(job)
        await Engine(isolated, store).prepare(job_id)
        row = store.get(job_id)
        if row["status"] != "dry_run":
            raise ValueError(f"Demo failed: {row['reason']}")
        print(f"Offline demo complete: {row['status']}\nNo applications were sent.\n{root}")
    finally:
        store.close()
    return root


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Private Zurich job application bot")
    parser.add_argument("--config", default="config.toml", help="Path to workspace configuration")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ["doctor", "run", "scan", "demo", "jobs"]:
        commands.add_parser(name)
    for name in ["prepare", "apply"]:
        command = commands.add_parser(name)
        command.add_argument("job_id")
    reconcile = commands.add_parser("reconcile")
    reconcile.add_argument("job_id")
    reconcile.add_argument("outcome", choices=["submitted", "not_submitted"])
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    # httpx INFO logs contain Telegram token-bearing URLs.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    store = None
    try:
        workspace = Workspace(args.config)
        if args.command == "doctor":
            print(json.dumps(doctor(workspace), ensure_ascii=False, indent=2))
            return
        if args.command == "demo":
            asyncio.run(demo(workspace))
            return
        database = workspace.path(workspace.config.paths.database)
        with process_lock(database.with_suffix(".lock")):
            store = Store(database)
            store.recover()
            engine = Engine(workspace, store)
            if args.command == "run":
                asyncio.run(run_bot(engine, store))
            elif args.command == "scan":
                print(json.dumps(asyncio.run(engine.scan()), indent=2))
            elif args.command == "jobs":
                for row in store.list(limit=50):
                    job = Job.model_validate_json(row["payload"])
                    print(f"{row['id']} [{row['status']}] {job.title} — {job.company}")
            elif args.command == "prepare":
                asyncio.run(engine.prepare(args.job_id))
                row = store.get(args.job_id)
                print(f"{row['status']}: {row['reason']}")
            elif args.command == "apply":
                print(asyncio.run(engine.apply(args.job_id)))
            else:
                row = store.get(args.job_id)
                if not row or row["status"] != "delivery_uncertain":
                    raise ValueError("Only a delivery_uncertain application can be reconciled")
                target = "submitted" if args.outcome == "submitted" else "needs_input"
                store.transition(args.job_id, target, "Outcome explicitly reconciled by owner via CLI")
                print(target)
    except KeyboardInterrupt:
        print("JobBot stopped.")
    except Exception as exc:
        # Avoid displaying credentials embedded in third-party exception messages.
        message = str(exc) if isinstance(exc, (ValueError, FileNotFoundError)) else type(exc).__name__
        parser.exit(1, f"JobBot: {message}\n")
    finally:
        if store:
            store.close()

