"""One persistent Telegram conversation for applications awaiting the owner's input."""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import secrets
from pathlib import Path

from .employer import employer_url
from .experience import saved_experience
from .matching import match_job
from .models import Fact, InputRequest, Job
from .onboarding import attachment_kind, put_document, save_json

PAGE_SIZE = 8


def button(label, data):
    return {"text": label, "callback_data": data}


def request_for(row) -> InputRequest:
    if row["input_request"]:
        return InputRequest.model_validate_json(row["input_request"])
    # Older installations only recorded the owner-facing reason.
    reason = row["reason"]
    upload = re.search(r"/attach " + re.escape(row["id"]) + r" ([a-z][a-z0-9_]{0,60})$", reason)
    if upload:
        kind = upload[1]
        return InputRequest(kind="upload", question=f"Upload your {kind.replace('_', ' ')}.", reference=kind)
    if reason.startswith("Missing answer: "):
        return InputRequest(kind="field", question=reason, reference=reason.removeprefix("Missing answer: "))
    if reason == "phone number is missing":
        return InputRequest(kind="field", question="What phone number should I use?", reference="profile.phone")
    if row["packet"] or reason.startswith(("Preparation failed", "Codex ", "OpenAI ", "LaTeX ", "Install ",
                                          "No application route", "Set OPENAI", "Multiple application routes")):
        return InputRequest(kind="manual", question=reason)
    return InputRequest(kind="question", question=reason.split("; ", 1)[0])


class Inbox:
    def __init__(self, engine, telegram):
        self.engine = engine
        self.store = engine.store
        self.telegram = telegram
        self.lock = asyncio.Lock()

    def focus(self):
        state = json.loads(self.store.setting("input_focus", "{}"))
        if state:
            row = self.store.get(state["id"])
            if row and row["status"] == "needs_input" and row["updated_at"] == state["version"]:
                workspace = self.engine.workspace
                if state["phase"] == "retry" or match_job(
                    Job.model_validate_json(row["payload"]), workspace.profile(), workspace.config.search
                ).eligible:
                    return state
        return {}

    def pending(self):
        workspace = self.engine.workspace
        profile = workspace.profile()
        return [row for row in self.store.pending()
                if match_job(Job.model_validate_json(row["payload"]), profile, workspace.config.search).eligible]

    async def show_list(self, page=0):
        rows = self.pending()
        if not rows:
            await self.telegram.send("No matching positions are waiting for input.")
            return
        page = min(page, (len(rows) - 1) // PAGE_SIZE)
        start = page * PAGE_SIZE
        lines = [f"Waiting for input · {len(rows)} positions", "Choose a position to open it."]
        keys = []
        for number, row in enumerate(rows[start:start + PAGE_SIZE], start + 1):
            job = Job.model_validate_json(row["payload"])
            status = " · later" if row["deferred"] else ""
            lines.append(f"{number}. {job.company[:65]} — {job.title[:120]} ({row['score']:.0%}){status}")
            keys.append([button(f"{number}. {job.company[:40]}", f"open:{row['id']}")])
        nav = []
        if page:
            nav.append(button("Previous", f"page:{page - 1}"))
        if start + PAGE_SIZE < len(rows):
            nav.append(button("Next", f"page:{page + 1}"))
        await self.telegram.send("\n".join(lines), keyboard=keys + ([nav] if nav else []))

    def saved_files(self):
        workspace = self.engine.workspace
        files = {}
        for doc in workspace.manifest().documents:
            path = workspace.path(doc.path)
            if doc.enabled and path.is_file() and path.stat().st_size <= 15_000_000:
                token = hashlib.sha256(f"{doc.kind}:{doc.path}".encode()).hexdigest()[:16]
                files[token] = path
        return files

    def can_reuse(self, row):
        request = request_for(row)
        return (request.kind == "question" and not request.reference and not request.choices
                and self.engine.workspace.config.ai.enabled
                and bool(saved_experience(request.question, self.engine.application_profile(row["id"]))))

    async def show(self, row, answering=False, link=False, choice_page=0):
        job = Job.model_validate_json(row["payload"])
        request = request_for(row)
        if link:
            request = InputRequest(kind="link", question="Paste the employer’s HTTPS application link for this exact position. "
                                   "JobBot will use this site to send your application in live auto mode.")
        token = secrets.token_hex(6)
        text = (f"Input required · {row['score']:.0%} match\n{job.title} — {job.company}\n"
                f"{job.location}\n{job.url}\nID {row['id']}\n\n{request.question}")
        keys = []
        if request.kind == "manual":
            if row["packet"]:
                text += f"\nGet the files with /documents {row['id']}."
                if self.engine.workspace.config.applications.adaptive_forms:
                    keys.append([button("Use employer form link", f"link:{token}")])
            keys.append([button("Retry application", f"retry:{token}")])
        elif link:
            text += "\nSend the link by itself."
        elif not answering:
            keys.append([button("Provide data", f"answer:{token}")])
        elif request.kind == "upload":
            text += "\nSend the file here as a document. I’ll save it for future applications."
            if self.saved_files():
                keys.append([button("Use a saved file", f"files:{token}")])
        else:
            if request.choices:
                text += "\nChoose one of these answers or type it exactly."
                start = choice_page * 8
                page = request.choices[start:start + 8]
                if any(len(choice) > 55 for choice in page):
                    text += "\n" + "\n".join(f"{i}. {choice}" for i, choice in enumerate(page, start + 1))
                    for i, choice in enumerate(page, start):
                        label = choice[:48] + "…" if len(choice) > 48 else choice
                        keys.append([button(f"{i + 1}. {label}", f"choice:{token}:{i}")])
                else:
                    keys.extend([button(choice, f"choice:{token}:{i}")] for i, choice in enumerate(page, start))
                nav = []
                if start:
                    nav.append(button("Previous", f"options:{token}:{choice_page - 1}"))
                if start + len(page) < len(request.choices):
                    nav.append(button("Next", f"options:{token}:{choice_page + 1}"))
                if nav:
                    text += f"\nOptions {start + 1}–{start + len(page)} of {len(request.choices)}"
                    keys.append(nav)
            if request.reference.startswith("profile."):
                text += "\nSend the value to save in your profile."
            else:
                scope = "this employer’s matching forms" if request.reference.startswith("answers.form_") else "future applications"
                if request.reference.startswith("answers.form_") and (
                    request.choices == ["I agree for this application"] or
                    re.search(r"applied|previous application|beworben", request.question, re.I)
                ):
                    scope = "this posting"
                text += f"\n\nSend one reply. I’ll remember it for {scope}."
                if request.kind == "question":
                    text += "\n\nTo add a verified CV fact, type fact: then the exact sentence you want on your CV."
                text += "\n\nFor this job alone, type only: then your answer."
        if answering:
            text += "\n\nI’ll recheck the application and submit if eligible in live auto mode."
        keys += [[button("Reject", f"reject:{token}"), button("Do later", f"later:{token}")],
                 [button("All pending positions", "page:0")]]
        await self.telegram.send(text, keyboard=keys)
        prior = self.focus()
        with self.store.transaction():
            if prior and prior["id"] != row["id"]:
                self.store.defer(prior["id"], True)
            self.store.defer(row["id"], False)
            self.store.set_setting("input_focus", json.dumps({
                "id": row["id"], "version": row["updated_at"], "token": token,
                "phase": "link" if link else "answer" if answering else "choose",
            }))

    async def next_prompt(self, preferred=""):
        rows = self.pending()
        row = next((r for r in rows if r["id"] == preferred), None)
        if not row:
            row = next((r for r in rows if not r["deferred"]), None)
        if row:
            if not row["deferred"] and self.can_reuse(row):
                self.retry(row)
            else:
                await self.show(row)

    async def select(self, job_id):
        row = next((r for r in self.pending() if r["id"] == job_id), None)
        if not row:
            await self.telegram.send("That position is no longer waiting for input. Use /pending.")
            return
        await self.show(row)

    async def callback(self, data):
        action, _, value = data.partition(":")
        if action == "page" and value.isdecimal():
            await self.show_list(int(value))
            return
        state = self.focus()
        if state.get("phase") == "retry":
            await self.telegram.send("I’m checking your last answer. Use /pending to see the list.")
            return
        if action == "open":
            await self.select(value)
            return
        token, _, index = value.partition(":")
        if not state or token != state["token"]:
            await self.telegram.send("That prompt is out of date. Use /pending to reopen a position.")
            return
        row = self.store.get(state["id"])
        if action == "later":
            self.store.defer(row["id"], True)
            self.store.set_setting("input_focus", "{}")
            await self.telegram.send("Saved for later. Open /pending whenever you’re ready.")
        elif action == "reject":
            self.store.transition(row["id"], "rejected", "Excluded by owner")
            await self.telegram.send("Position rejected.")
        elif action == "answer":
            await self.show(row, answering=True)
        elif action == "options" and state["phase"] == "answer" and index.isdecimal():
            if int(index) * 8 < len(request_for(row).choices):
                await self.show(row, answering=True, choice_page=int(index))
        elif action == "link" and self.engine.workspace.config.applications.adaptive_forms:
            await self.show(row, link=True)
        elif action == "retry":
            self.retry(row)
        elif action == "files" and state["phase"] == "answer" and request_for(row).kind == "upload":
            keys = [[button(path.name[:55], f"file:{token}:{key}")]
                    for key, path in self.saved_files().items()]
            keys.append([button("Do later", f"later:{token}")])
            kind = request_for(row).reference.replace("_", " ")
            await self.telegram.send(f"Choose the file to use as your {kind} for this and future applications. "
                                     "Selecting it will recheck this application immediately.", keyboard=keys)
        elif action == "file" and state["phase"] == "answer" and request_for(row).kind == "upload":
            saved = self.saved_files().get(index)
            if not saved:
                raise ValueError("This file is unavailable. Reopen /pending to choose another.")
            await self.reply({}, saved_file=saved)
        elif action == "choice" and state["phase"] == "answer" and index.isdecimal():
            choices = request_for(row).choices
            if int(index) < len(choices):
                await self.reply({"text": choices[int(index)]})

    def retry(self, row, related=None):
        self.store.set_setting("input_focus", json.dumps({
            "id": row["id"], "version": row["updated_at"], "phase": "retry",
            **({"related": related} if related else {}),
        }))

    async def reply(self, message, *, attachment_row=None, saved_file=None):
        state = self.focus()
        if attachment_row is None and state.get("phase") not in {"answer", "link"}:
            raise ValueError("Choose Provide data on the current position or open /pending.")
        row = attachment_row if attachment_row is not None else self.store.get(state["id"])
        request = request_for(row)
        workspace = self.engine.workspace
        upload = message.get("document")
        if saved_file:
            data = saved_file.read_bytes()
            suffix = saved_file.suffix.lower()
        elif request.kind == "upload":
            if not upload:
                raise ValueError("Please send the requested file as a document.")
            data = await self.telegram.download(upload)
            suffix = Path(upload.get("file_name", "")).suffix.lower()
        elif upload or not message.get("text", "").strip():
            raise ValueError("Reply with text to answer this question.")
        if self.engine.lock.locked():
            await self.telegram.send("I received your reply. I’ll save it as soon as the current application finishes.")
        related = []
        async with self.engine.lock:
            if (self.focus() != state or self.store.setting("setup_draft")
                    or self.store.get(row["id"])["updated_at"] != row["updated_at"]):
                raise ValueError("This question changed. Open /pending to check it again.")
            if state.get("phase") == "link" and attachment_row is None:
                url = employer_url(message["text"].strip())
                self.store.set_setting(f"employer_url:{row['id']}", url)
            elif request.kind == "upload":
                manifest = workspace.manifest()
                path = workspace.path(workspace.config.paths.documents)
                put_document(workspace, manifest, path.parent / "documents", attachment_kind(request.reference),
                             suffix, data)
                save_json(path, manifest.model_dump())
            else:
                reply = message["text"].strip()
                self.save_answer(row["id"], request, reply)
                if (request.kind == "field" and request.reference.startswith("answers.form_")
                        and not reply.casefold().startswith("only:")
                        and request.choices != ["I agree for this application"]):
                    key = request.reference.removeprefix("answers.")
                    for peer in self.pending():
                        if peer["id"] == row["id"] or peer["deferred"] or request_for(peer) != request:
                            continue
                        if key not in json.loads(self.store.setting(f"answers:{peer['id']}", "{}")):
                            related.append({"id": peer["id"], "version": peer["updated_at"]})
            if state and state["id"] != row["id"]:
                self.store.defer(state["id"], True)
            if attachment_row is not None:
                self.store.defer(row["id"], False)
            self.retry(row, related)
        if related:
            await self.telegram.send(f"Saved. Rechecking {1 + len(related)} applications with this same field.")
        else:
            await self.telegram.send(f"Saved. Rechecking application {row['id']}.")

    def save_answer(self, job_id, request, text):
        workspace = self.engine.workspace
        profile = workspace.profile()
        prefix, _, body = text.partition(":")
        once = prefix.casefold() == "only" and ":" in text
        fact = prefix.casefold() == "fact" and ":" in text
        answer = body.strip() if once or fact else text
        if not answer or len(answer) > 3000:
            raise ValueError("Send an answer between 1 and 3,000 characters.")
        if request.choices and answer not in request.choices:
            raise ValueError("Choose one of the listed options.")
        if fact:
            if request.kind != "question" or answer.casefold() in {"yes", "no"}:
                raise ValueError("Use fact: with a complete CV statement for a qualification question.")
            if not any(f.verified and f.text == answer for f in profile.facts):
                identifier = hashlib.sha256(answer.encode()).hexdigest()[:16]
                profile.facts.append(Fact(id=f"reply_{identifier}", text=answer, verified=True))
        elif request.reference.startswith("profile."):
            name = request.reference.removeprefix("profile.")
            if once:
                raise ValueError("This field updates your profile. Send the value or choose Do later.")
            if name in {"first_name", "last_name"}:
                profile.answers[name] = answer
            elif name in {"phone", "email", "full_name", "city"}:
                setattr(profile, name, answer)
            else:
                raise ValueError("Unsupported profile field. Check the route configuration.")
        else:
            key = (request.reference.removeprefix("answers.") if request.reference
                   else "Question: " + request.question)
            scoped = json.loads(self.store.setting(f"answers:{job_id}", "{}"))
            if once:
                scoped[key] = answer
                self.store.set_setting(f"answers:{job_id}", json.dumps(scoped))
                return
            if key in scoped:
                del scoped[key]
                self.store.set_setting(f"answers:{job_id}", json.dumps(scoped))
            profile.answers[key] = answer
        save_json(workspace.path(workspace.config.paths.profile), profile.model_dump())
