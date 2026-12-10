from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import secrets
from pathlib import Path

import httpx
from dotenv import set_key

from .engine import Engine
from .models import Artifact, Job, Packet
from .onboarding import Onboarding, attachment_kind, put_document, save_json
from .network import tls_context
from .pairing import pairing_chat
from .store import Store

log = logging.getLogger(__name__)

HELP = """JobBot commands
/setup — set up or replace your personal profile and search preferences
/feedback ID text — apply writing feedback to future AI drafts
/attach ID kind — use as the caption of a requested file
/status — setup, mode, and application totals
/scan — search now
/jobs — recent offers and IDs
/show ID — offer, match, and application result
/documents ID — get the exact prepared attachments
/apply ID — submit a prepared application in live review/auto mode
/retry ID — regenerate after updating facts or documents
/reject ID — exclude an application
/pause — pause submissions immediately
/resume — resume configured behavior
/reconcile ID submitted — mark an uncertain send as manually confirmed
/reconcile ID retry — permit retry AFTER checking it was not submitted
/help — this message

Settings are read at startup. Restart after editing config.toml or .env.
Profile and attachment files are read when preparing applications.
"""


class TelegramError(RuntimeError):
    pass


class Telegram:
    def __init__(self, token: str, chat_id: int, client: httpx.AsyncClient):
        if not token or chat_id <= 0:
            raise ValueError("Configure TELEGRAM_BOT_TOKEN and a positive private TELEGRAM_CHAT_ID")
        self.base = f"https://api.telegram.org/bot{token}/"
        self.file_base = f"https://api.telegram.org/file/bot{token}/"
        self.chat_id = chat_id
        self.client = client

    async def call(self, method: str, payload: dict, **kwargs):
        try:
            response = await self.client.post(self.base + method, data=payload, **kwargs)
            response.raise_for_status()
            result = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            # Exception messages may contain the bot token in the request URL.
            raise TelegramError(f"Telegram {method} failed ({type(exc).__name__})") from None
        if not result.get("ok"):
            raise TelegramError(f"Telegram rejected {method} ({result.get('error_code', 'unknown')})")
        return result.get("result")

    async def send(self, text: str):
        for offset in range(0, len(text), 3900):
            await self.call("sendMessage", {"chat_id": self.chat_id, "text": text[offset:offset + 3900],
                                            "link_preview_options": '{"is_disabled":true}'})

    async def download(self, document: dict) -> bytes:
        limit = 15_000_000
        if document.get("file_size", 0) > limit:
            raise ValueError("Files must be 15 MB or smaller.")
        info = await self.call("getFile", {"file_id": document["file_id"]})
        try:
            async with self.client.stream("GET", self.file_base + info["file_path"], timeout=60,
                                          follow_redirects=False) as response:
                response.raise_for_status()
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    data.extend(chunk)
                    if len(data) > limit:
                        raise ValueError("Files must be 15 MB or smaller.")
        except httpx.HTTPError:
            raise TelegramError("Telegram file download failed. Resend the file.") from None
        return bytes(data)

    async def document(self, path: Path, caption: str):
        with path.open("rb") as file:
            await self.call("sendDocument", {"chat_id": self.chat_id, "caption": caption[:1000]},
                            files={"document": (path.name, file)}, timeout=60)


class Bot:
    def __init__(self, telegram: Telegram, engine: Engine, store: Store):
        self.telegram = telegram
        self.engine = engine
        self.store = store
        self.setup = Onboarding(engine.workspace, store, telegram)
        self.scan_wakeup = asyncio.Event()
        self.background: set[asyncio.Task] = set()

    def spawn(self, coroutine):
        task = asyncio.create_task(coroutine)
        self.background.add(task)
        task.add_done_callback(self.background.discard)

    async def scan(self):
        try:
            summary = await self.engine.scan()
            await self.telegram.send("Scan finished. " + str(summary))
        except Exception as exc:
            await self.telegram.send(f"Scan failed ({type(exc).__name__}). Check local configuration.")

    async def action(self, operation: str, job_id: str):
        try:
            if operation == "apply":
                message = await self.engine.apply(job_id)
            else:
                await self.engine.prepare(job_id)
                row = self.store.get(job_id)
                message = f"{row['status']}: {row['reason']}"
            await self.telegram.send(message)
        except ValueError as exc:
            await self.telegram.send(str(exc))
        except Exception as exc:
            await self.telegram.send(f"Command failed ({type(exc).__name__}). Check local configuration.")

    async def handle(self, update: dict):
        message = update.get("message", {})
        chat = message.get("chat", {})
        if chat.get("id") != self.telegram.chat_id or chat.get("type") != "private":
            return
        update_id = update.get("update_id")
        if update_id is not None:
            previous = json.loads(self.store.setting("setup_reply", "{}"))
            if previous.get("update_id") == update_id:
                await self.telegram.send(previous["text"])
                return
        text = message.get("text") or message.get("caption", "")
        command = text.split(maxsplit=1)[0].split("@", 1)[0].lower() if text.strip() else ""
        workspace = self.engine.workspace
        draft = self.setup.draft()
        if command == "/setup" or command == "/start" and (draft or self.needs_setup()):
            async with self.engine.lock:
                reply = self.setup.begin()
            await self.telegram.send(reply)
            return
        if draft and command == "/cancel":
            self.store.set_setting("setup_draft", "")
            self.scan_wakeup.set()
            await self.telegram.send("Setup cancelled. Use /setup to start again.")
            return
        if draft and (not command.startswith("/") or command in {"/done", "/skip"}):
            try:
                reply = await self.setup.reply(draft, message)
            except ValueError as exc:
                reply = str(exc)
            if update_id is not None:
                self.store.set_setting("setup_reply", json.dumps({"update_id": update_id, "text": reply}))
            if not self.setup.draft():
                self.scan_wakeup.set()
            await self.telegram.send(reply)
            return
        if command == "/feedback":
            parts = text.split(maxsplit=2)
            try:
                if len(parts) != 3:
                    raise ValueError("Use /feedback ID followed by your comments about the CV or letter.")
                self.store.record_feedback(parts[1], parts[2])
                reply = "Saved for future AI drafts."
            except ValueError as exc:
                reply = str(exc)
            await self.telegram.send(reply)
            return
        if command == "/attach":
            parts = text.split()
            try:
                if len(parts) != 3 or "document" not in message:
                    raise ValueError("Upload a document with caption /attach ID kind.")
                job_id, kind = parts[1], attachment_kind(parts[2])
                row = self.store.get(job_id)
                if not row or row["status"] != "needs_input" or not row["reason"].endswith(f"/attach {job_id} {kind}"):
                    raise ValueError("Use the job ID and exact document kind from the missing-document request.")
                upload = message["document"]
                data = await self.telegram.download(upload)
                async with self.engine.lock:
                    manifest = workspace.manifest()
                    path = workspace.path(workspace.config.paths.documents)
                    put_document(workspace, manifest, path.parent / "documents", kind,
                                 Path(upload.get("file_name", "")).suffix.lower(), data)
                    save_json(path, manifest.model_dump())
                self.spawn(self.action("retry", job_id))
                reply = f"Saved {kind}. Checking application {job_id} again."
            except ValueError as exc:
                reply = str(exc)
            await self.telegram.send(reply)
            return
        parts = text.split()
        if not parts:
            return
        command = parts[0].split("@", 1)[0].lower()
        job_id = parts[1] if len(parts) > 1 else ""
        if command in {"/start", "/help"}:
            await self.telegram.send(HELP)
        elif command == "/status":
            if self.needs_setup() or draft:
                await self.telegram.send("Profile setup is pending. Use /start to continue.")
                return
            issues = self.engine.workspace.readiness()
            live = self.engine.live_issues()
            search = workspace.config.search
            locations = ", ".join(f"{p.mode} {p.region}" for p in search.work_preferences)
            await self.telegram.send(
                f"Mode: {self.engine.workspace.config.applications.mode}\n"
                f"AI: {workspace.config.ai.provider if workspace.config.ai.enabled else 'offline'}\n"
                f"LinkedIn discovery: {workspace.linkedin_status()}\n"
                f"Work preferences: {locations or ', '.join(search.regions)}\n"
                f"Roles: {', '.join(search.roles)}\nEmployment: {', '.join(search.employment_types) or 'any'}\n"
                f"Applications: {self.store.summary()}\n"
                f"Setup: {'; '.join(issues) if issues else 'ready'}\n"
                f"Live gate: {'; '.join(live) if live else 'enabled'}"
            )
        elif command == "/scan":
            if self.engine.lock.locked():
                await self.telegram.send("A scan or application is already running.")
            else:
                self.spawn(self.scan())
                await self.telegram.send("Searching configured sources.")
        elif command in {"/pause", "/resume"}:
            self.store.set_setting("paused", "1" if command == "/pause" else "0")
            await self.telegram.send("Submissions paused. A submission already in progress may finish."
                                     if command == "/pause" else "Configured behavior resumed.")
        elif command == "/jobs":
            rows = self.store.list(limit=15)
            lines = []
            for row in rows:
                job = Job.model_validate_json(row["payload"])
                lines.append(f"{row['id']} [{row['status']}] {job.title} — {job.company}")
            await self.telegram.send("\n".join(lines) or "No offers yet. Enable sources in config.toml.")
        elif command in {"/show", "/documents", "/apply", "/retry", "/reject", "/reconcile"}:
            row = self.store.get(job_id)
            if not row:
                await self.telegram.send("Use a job ID from /jobs, for example /show 123456abcdef")
                return
            if command == "/show":
                job = Job.model_validate_json(row["payload"])
                await self.telegram.send(f"{job.title} — {job.company}\n{job.location}\n{job.url}\n"
                                         f"{row['status']} | match {row['score']:.0%}\n{row['reason']}")
            elif command == "/documents":
                if not row["packet"]:
                    await self.telegram.send("No documents prepared yet; check /show ID for missing information.")
                    return
                packet = Packet.model_validate_json(row["packet"])
                packet.verify()
                for artifact in packet.attachments:
                    path = self.engine.workspace.path(artifact.path)
                    await self.telegram.document(path, f"{job_id}: {artifact.kind}")
            elif command in {"/apply", "/retry"}:
                self.spawn(self.action(command[1:], job_id))
                await self.telegram.send(f"Processing {job_id}.")
            elif command == "/reject":
                if row["status"] in {"submitted", "submitting", "delivery_uncertain"}:
                    await self.telegram.send("Cannot reject an application with a submitted or uncertain outcome.")
                else:
                    self.store.transition(job_id, "rejected", "Excluded by owner")
                    await self.telegram.send("Offer excluded.")
            else:
                result = parts[2] if len(parts) > 2 else ""
                if row["status"] != "delivery_uncertain" or result not in {"submitted", "retry"}:
                    await self.telegram.send("Use /reconcile ID submitted|retry only for an uncertain outcome, "
                                             "after checking the employer or sent email.")
                else:
                    target = "submitted" if result == "submitted" else "needs_input"
                    self.store.transition(job_id, target, "Outcome reconciled explicitly by owner")
                    await self.telegram.send(f"Application reconciled as {target}.")
        else:
            await self.telegram.send("Unknown command. Use /help.")

    async def poll(self):
        offset = int(self.store.setting("telegram_offset", "0"))
        while True:
            try:
                updates = await self.telegram.call("getUpdates", {
                    "offset": offset, "timeout": 25, "allowed_updates": '["message"]',
                }, timeout=35)
                for update in updates or []:
                    try:
                        await self.handle(update)
                    except TelegramError:
                        raise
                    except Exception as exc:
                        log.warning("Telegram command failed: %s", type(exc).__name__)
                        await self.telegram.send("Command could not finish. Check local files and configuration.")
                    offset = update["update_id"] + 1
                    self.store.set_setting("telegram_offset", str(offset))
            except TelegramError as exc:
                log.warning("%s", exc)
                await asyncio.sleep(5)

    def needs_setup(self):
        workspace = self.engine.workspace
        path = workspace.path(workspace.config.paths.profile)
        return not path.exists() or workspace.profile().is_placeholder

    async def deliver_notifications(self):
        rows = self.store.db.execute("SELECT * FROM events WHERE sent=0 ORDER BY id LIMIT 20").fetchall()
        for row in rows:
            await self.telegram.send(row["message"])
            self.store.db.execute("UPDATE events SET sent=1 WHERE id=?", (row["id"],))
        files = self.store.db.execute("""
            SELECT f.*, e.job_id FROM event_files f JOIN events e ON e.id=f.event_id
            WHERE e.sent=1 AND f.sent=0 ORDER BY f.event_id,f.position LIMIT 20
        """).fetchall()
        for item in files:
            artifact = Artifact.model_validate_json(item["artifact"])
            path = self.engine.workspace.path(artifact.path)
            if path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == artifact.sha256:
                await self.telegram.document(path, f"{item['job_id']} • {artifact.kind} as submitted")
            else:
                await self.telegram.send(f"Archived attachment {artifact.kind} for {item['job_id']} is missing or changed.")
            self.store.db.execute("UPDATE event_files SET sent=1 WHERE event_id=? AND position=?",
                                  (item["event_id"], item["position"]))

    async def notifications(self):
        while True:
            try:
                await self.deliver_notifications()
            except TelegramError:
                pass
            await asyncio.sleep(2)

    async def scheduler(self):
        while True:
            try:
                if not self.needs_setup() and not self.setup.draft():
                    await self.engine.scan()
            except Exception as exc:
                log.warning("Scheduled scan failed: %s", type(exc).__name__)
            try:
                await asyncio.wait_for(self.scan_wakeup.wait(), self.engine.workspace.config.bot.poll_interval_seconds)
            except TimeoutError:
                pass
            self.scan_wakeup.clear()

    async def run(self):
        self.store.recover()
        if self.needs_setup() or self.setup.draft():
            await self.telegram.send(self.setup.begin())
        else:
            await self.telegram.send("JobBot started. Use /status to check setup and /help for commands.")
        try:
            await asyncio.gather(self.poll(), self.scheduler(), self.notifications())
        finally:
            for task in self.background:
                task.cancel()
            await asyncio.gather(*self.background, return_exceptions=True)


async def run_bot(engine: Engine, store: Store):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    try:
        chat_id = int(os.environ.get("TELEGRAM_CHAT_ID") or "0")
    except ValueError:
        raise ValueError("TELEGRAM_CHAT_ID must be a positive numeric private chat ID") from None
    async with httpx.AsyncClient(timeout=35, verify=tls_context()) as client:
        if not token:
            raise ValueError("Set TELEGRAM_BOT_TOKEN in your local .env before starting JobBot.")
        if not chat_id:
            # Pair locally before permitting any chat to send or receive personal data.
            transport = Telegram(token, 1, client)
            identity = await transport.call("getMe", {})
            code = secrets.token_urlsafe(24)
            print(f"Open this private pairing link on your own Telegram account and press Start:\n"
                  f"https://t.me/{identity['username']}?start={code}", flush=True)
            offset = 0
            while not chat_id:
                updates = await transport.call("getUpdates", {"offset": offset, "timeout": 25,
                                               "allowed_updates": '["message"]'}, timeout=35)
                chat_id = pairing_chat(updates or [], code)
                if updates:
                    offset = updates[-1]["update_id"] + 1
            env_path = engine.workspace.root / ".env"
            set_key(env_path, "TELEGRAM_CHAT_ID", str(chat_id), quote_mode="never")
            store.set_setting("telegram_offset", str(offset))
        await Bot(Telegram(token, chat_id, client), engine, store).run()

