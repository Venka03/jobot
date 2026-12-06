from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path

import httpx

from .engine import Engine
from .models import Job, Packet
from .network import tls_context
from .store import Store

log = logging.getLogger(__name__)

HELP = """JobBot commands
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

    async def document(self, path: Path, caption: str):
        with path.open("rb") as file:
            await self.call("sendDocument", {"chat_id": self.chat_id, "caption": caption[:1000]},
                            files={"document": (path.name, file)}, timeout=60)


class Bot:
    def __init__(self, telegram: Telegram, engine: Engine, store: Store):
        self.telegram = telegram
        self.engine = engine
        self.store = store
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
        text = message.get("text", "")
        parts = text.split()
        if not parts:
            return
        command = parts[0].split("@", 1)[0].lower()
        job_id = parts[1] if len(parts) > 1 else ""
        if command in {"/start", "/help"}:
            await self.telegram.send(HELP)
        elif command == "/status":
            issues = self.engine.workspace.readiness()
            live = self.engine.live_issues()
            await self.telegram.send(
                f"Mode: {self.engine.workspace.config.applications.mode}\n"
                f"Regions: {', '.join(self.engine.workspace.config.search.regions)}\n"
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

    async def notifications(self):
        while True:
            rows = self.store.db.execute("SELECT * FROM events WHERE sent=0 ORDER BY id LIMIT 20").fetchall()
            for row in rows:
                try:
                    await self.telegram.send(row["message"])
                except TelegramError:
                    break
                self.store.db.execute("UPDATE events SET sent=1 WHERE id=?", (row["id"],))
            await asyncio.sleep(2)

    async def scheduler(self):
        while True:
            try:
                await self.engine.scan()
            except Exception as exc:
                log.warning("Scheduled scan failed: %s", type(exc).__name__)
            await asyncio.sleep(self.engine.workspace.config.bot.poll_interval_seconds)

    async def run(self):
        self.store.recover()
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
        await Bot(Telegram(token, chat_id, client), engine, store).run()

