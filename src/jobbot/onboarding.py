"""Persistent conversation for one owner and one workspace."""
from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from uuid import uuid4

from .config import SourceConfig, WorkPreference, atomic_write
from .intake import SuggestedFact, Suggestions, analyze, cv_text, linkedin_context
from .matching import EMPLOYMENT
from .models import Document, DocumentManifest, Fact, Profile

PROMPTS = {
    "files": "Send your CV as a .tex file, PDF, or both. Caption the CV PDF cv. You can also send supporting "
             "documents with a caption such as degree_certificate, transcript or references. Send /done when ready. A LaTeX template with %%JOBBOT_CONTENT%% keeps your layout; other CVs use a tailored layout.",
    "pdf": "Which CV should I send? Reply with one word.\n\n"
           "original — Approve your entire uploaded PDF when the selected facts and their order are unchanged.\n\n"
           "tailor — Always generate a CV from your verified facts.",
    "linkedin": "Optionally send your LinkedIn /in/ profile URL, paste skills, posts or events, or upload selected "
                "Skills.csv, Shares.csv, Events.csv, Positions.csv or Education.csv exports. The URL is included "
                "in your CV contact links. The supplied activity helps suggest roles. Send /done or /skip.",
    "ai": "Choose chatgpt, api or offline. ChatGPT uses your local Codex CLI sign-in (run codex login on this "
          "computer). API uses OPENAI_API_KEY in your local .env. Both send CV text and selected LinkedIn "
          "context for analysis, and later send job text, verified facts and writing feedback for tailoring.",
    "contact": "Send Given name | Family name | email | city | phone. City and phone are optional. "
               "For a single name or custom display name, use Full name | email.",
    "employment": "Which employment types should I include? Send internship, working student, full time, part time, "
                  "contract, or a comma-separated selection. Use any to include unspecified contracts.",
    "work": "Send work preferences in priority order, separated by commas or new lines, e.g. local Zurich, hybrid Munich, remote Worldwide. "
            "local includes onsite and hybrid city jobs. Use onsite or hybrid for an explicit mode, or remote "
            "with a region. Worldwide requires an offer open worldwide. Send default for local Zurich.",
    "boards": "Regional discovery includes jobs.ch city searches, Arbeitnow and, for remote preferences, Himalayas. "
              "Send /done to add the Qube Research & Technologies and Digital Asset employer boards, or send "
              "your own list as greenhouse BOARD or lever BOARD, one per line. Send regional to use just the "
              "location-based sources and your existing configured feeds.",
    "mode": "Choose auto to submit eligible applications through supported employer forms and your enabled routes, review for /apply "
            "approval, or dry_run for previews. Live delivery also requires JOBBOT_LIVE=1 on this computer.",
}

REPLY_WORDS = {
    PROMPTS["files"]: ("cv", "degree_certificate", "transcript", "references"),
    PROMPTS["pdf"]: ("original", "tailor"),
    PROMPTS["ai"]: ("chatgpt", "api", "offline"),
    PROMPTS["contact"]: ("Given name | Family name | email | city | phone", "Full name | email"),
    PROMPTS["employment"]: ("internship", "working student", "full time", "part time", "contract", "any"),
    PROMPTS["work"]: ("local Zurich", "hybrid Munich", "remote Worldwide", "local", "onsite", "hybrid",
                      "remote", "default"),
    PROMPTS["boards"]: ("greenhouse BOARD", "lever BOARD", "regional"),
    PROMPTS["mode"]: ("auto", "review", "dry_run"),
}

TEMPLATE = r"""\documentclass[11pt,a4paper]{article}
\usepackage[utf8]{inputenc}
\usepackage[T1]{fontenc}
\usepackage[margin=22mm]{geometry}
\begin{document}
{\LARGE %%JOBBOT_NAME%%}\\
%%JOBBOT_CONTACT%%
%%JOBBOT_CONTENT%%
\end{document}
"""


def save_json(path, value):
    atomic_write(path, json.dumps(value, ensure_ascii=False, indent=2).encode())


def attachment_kind(caption: str) -> str:
    kind = caption.strip().lower()
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,60}", kind) or kind in {"cv", "motivation_letter"}:
        raise ValueError("Caption the attachment with its kind, e.g. degree_certificate or references.")
    return kind


def put_document(workspace, manifest, directory, kind, suffix, data):
    if suffix not in {".pdf", ".docx", ".png", ".jpg", ".jpeg"}:
        raise ValueError("Supporting files must be PDF, DOCX, PNG or JPEG.")
    path = directory / f"{kind}{suffix}"
    relative = str(path.relative_to(workspace.root))
    prior = next((d for d in manifest.documents if d.kind == kind), None)
    if prior:
        prior.path, prior.enabled = relative, True
    else:
        manifest.documents.append(Document(kind=kind, path=relative, enabled=True,
                                           keywords=[kind.replace("_", " ")]))
    atomic_write(path, data)


def selected(text, options):
    picks = []
    for value in text.split(","):
        value = value.strip()
        if value.isdecimal():
            index = int(value)
            if not 1 <= index <= len(options):
                raise ValueError("Choose a number from the displayed list.")
            value = options[index - 1]
        if value and value not in picks:
            picks.append(value)
    return picks


def prompt(draft):
    stage = draft["stage"]
    if stage == "facts":
        facts = draft["suggestions"]["facts"]
        items = "\n".join(f"{i}. {f['text']}" for i, f in enumerate(facts, 1))
        return f"Review candidate statements before they can appear in applications.\n{items}\n" + (
            "Send all or the comma-separated numbers to verify. Or send replacement facts, one per line.")
    if stage == "roles":
        items = "\n".join(f"{i}. {role}" for i, role in enumerate(draft["suggestions"]["roles"], 1))
        return (f"Which roles do you want, highest priority first?\n{items}\nSend numbers or custom titles, "
                "separated by commas. Omitted suggestions are skipped. Prefix a number or title with ! to veto it.")
    return PROMPTS[stage]


class Onboarding:
    def __init__(self, workspace, store, telegram):
        self.workspace, self.store, self.telegram = workspace, store, telegram

    def draft(self):
        value = self.store.setting("setup_draft")
        return json.loads(value) if value else None

    def begin(self):
        draft = self.draft() or {"stage": "files", "folder": f"personal/intake/{uuid4().hex}",
                                 "manifest": {"documents": []}, "context": "", "links": []}
        self.store.set_setting("setup_draft", json.dumps(draft))
        return prompt(draft)

    async def reply(self, draft, message):
        text = message.get("text", "").strip()
        stage = draft["stage"]
        folder = self.workspace.path(draft["folder"])
        upload = message.get("document")
        if stage == "files":
            if upload:
                suffix = Path(upload.get("file_name", "")).suffix.lower()
                caption = message.get("caption", "").strip().lower()
                is_cv = suffix == ".tex" or (suffix == ".pdf" and caption == "cv")
                kind = "" if is_cv else attachment_kind(caption)
                data = await self.telegram.download(upload)
                if is_cv:
                    if suffix == ".pdf" and b"%PDF-" not in data[:1024]:
                        raise ValueError("This CV file does not contain a PDF header. Please resend the PDF.")
                    if suffix == ".tex":
                        data.decode("utf-8-sig")
                    atomic_write(folder / ("original" + suffix), data)
                else:
                    manifest = DocumentManifest.model_validate(draft["manifest"])
                    put_document(self.workspace, manifest, folder / "documents", kind, suffix, data)
                    draft["manifest"] = manifest.model_dump()
                result = "Saved. Send another file or /done."
            elif text == "/done" and any((folder / f"original.{ext}").is_file() for ext in ("tex", "pdf")):
                draft["stage"] = "pdf" if (folder / "original.pdf").exists() else "linkedin"
                result = prompt(draft)
            else:
                result = PROMPTS["files"]
        elif stage == "pdf":
            if text.lower() not in {"original", "tailor"}:
                raise ValueError(PROMPTS["pdf"])
            draft.update(use_original=text.lower() == "original", stage="linkedin")
            result = prompt(draft)
        elif stage == "linkedin":
            if text in {"/done", "/skip"}:
                draft["stage"] = "ai"
            elif text.startswith("https://"):
                url = urlsplit(text)
                if url.hostname not in {"linkedin.com", "www.linkedin.com"} or not url.path.startswith("/in/"):
                    raise ValueError("Send your https://www.linkedin.com/in/... profile link.")
                draft["links"] = [f"https://www.linkedin.com{url.path}"]
            else:
                context = linkedin_context(upload["file_name"], await self.telegram.download(upload)) if upload else text
                draft["context"] = (draft["context"] + "\n" + context)[:24000]
            result = prompt(draft) if draft["stage"] == "ai" else "Saved for role suggestions. Send more or /done."
        elif stage == "ai":
            if text.lower() not in {"chatgpt", "api", "offline"}:
                raise ValueError(PROMPTS["ai"])
            draft["provider"] = text.lower()
            cfg = self.workspace.config.ai.model_copy(update={"enabled": text.lower() != "offline",
                                                    "provider": "chatgpt" if text.lower() == "chatgpt" else "api"})
            evidence = await asyncio.to_thread(cv_text, folder)
            choices = await analyze(cfg, self.telegram.client, evidence, draft["context"])
            draft["suggestions"] = choices.model_dump()
            draft["stage"] = "facts"
            result = prompt(draft)
        elif stage == "facts":
            suggestions = Suggestions.model_validate(draft["suggestions"])
            if text.lower() == "all":
                facts = suggestions.facts
            elif re.fullmatch(r"[0-9,\s]+", text):
                indices = selected(text, [str(i) for i in range(1, len(suggestions.facts) + 1)])
                facts = [suggestions.facts[int(i)-1] for i in indices]
            else:
                facts = [SuggestedFact(text=line.strip(), tags=[], category="Experience and education")
                         for line in text.splitlines() if line.strip()]
            if not facts:
                raise ValueError("Send at least one verified CV statement, one per line.")
            draft["facts"] = [Fact(id=f"fact_{i}", verified=True, **f.model_dump()).model_dump()
                              for i, f in enumerate(facts, 1)]
            draft["stage"] = "contact"
            result = prompt(draft)
        elif stage == "contact":
            fields = [part.strip() for part in text.split("|")]
            answers = {}
            if 3 <= len(fields) <= 5 and "@" in fields[2]:
                first, last, email, city, phone = (fields + ["", ""])[:5]
                name = (first + " " + last).strip()
                answers = {"first_name": first, "last_name": last}
            elif 2 <= len(fields) <= 4 and "@" in fields[1]:
                name, email, city, phone = (fields + ["", ""])[:4]
            else:
                raise ValueError(PROMPTS["contact"])
            profile = Profile(full_name=name, email=email, city=city, phone=phone, is_placeholder=False,
                              facts=draft["facts"], links=draft["links"], answers=answers)
            issues = profile.readiness(self.workspace.config.applications.require_phone)
            if issues:
                raise ValueError(", ".join(issues))
            draft["profile"] = profile.model_dump()
            draft["stage"] = "roles"
            result = prompt(draft)
        elif stage == "roles":
            roles, excluded = [], []
            for part in text.split(","):
                part = part.strip()
                target = excluded if part.startswith("!") else roles
                for role in selected(part.lstrip("!"), draft["suggestions"]["roles"]):
                    if role not in target:
                        target.append(role)
            if not roles or set(roles) & set(excluded):
                raise ValueError("Choose at least one role, with each choice either included or excluded.")
            draft.update(roles=roles, excluded_roles=excluded, stage="employment")
            result = prompt(draft)
        elif stage == "employment":
            types = [] if text.lower() == "any" else selected(text.lower().replace("-", " "), [])
            if (not types and text.lower() != "any") or set(types) - EMPLOYMENT.keys():
                raise ValueError(PROMPTS["employment"])
            draft.update(employment_types=types, stage="work")
            result = prompt(draft)
        elif stage == "work":
            prefs = []
            choices = "local Zurich" if text.lower() == "default" else text
            for line in re.split(r"\r?\n|,\s*(?=(?:local|remote|onsite|hybrid)\s)", choices, flags=re.I):
                mode, _, region = line.strip().partition(" ")
                if mode.lower() not in {"local", "remote", "onsite", "hybrid"} or not region.strip():
                    raise ValueError(PROMPTS["work"])
                if region.strip().lower() == "worldwide" and mode.lower() != "remote":
                    raise ValueError("Use Worldwide with remote.")
                prefs.append(WorkPreference(mode=mode.lower(), region=region.strip()).model_dump())
            if not prefs:
                raise ValueError(PROMPTS["work"])
            draft.update(work_preferences=prefs, stage="boards")
            result = prompt(draft)
        elif stage == "boards":
            boards = []
            if text == "/done":
                text = "greenhouse quberesearchandtechnologies\ngreenhouse digitalassetcorp"
            if text.lower() != "regional":
                for line in text.splitlines():
                    kind, _, board = line.strip().partition(" ")
                    if kind not in {"greenhouse", "lever"} or not re.fullmatch(r"[a-zA-Z0-9_-]+", board):
                        raise ValueError(PROMPTS["boards"])
                    boards.append(SourceConfig(name=f"{kind}-{board}", kind=kind, board=board, enabled=True).model_dump())
            draft.update(boards=boards, stage="mode")
            result = prompt(draft)
        else:
            if text.lower() not in {"auto", "review", "dry_run"}:
                raise ValueError(PROMPTS["mode"])
            self.activate(draft, folder, text.lower())
            self.store.set_setting("setup_draft", "")
            return ("Setup complete. Scanning with your new preferences. Mode: " + text.lower() +
                    ". Use /status for live delivery requirements and /help for commands.")
        self.store.set_setting("setup_draft", json.dumps(draft, ensure_ascii=False))
        return result

    def activate(self, draft, folder, mode):
        tex = folder / "original.tex"
        template = tex.read_text(encoding="utf-8-sig") if tex.exists() else ""
        # Preserve the source and use the standard tailored layout for unmarked CVs.
        template_path = folder / "cv/base.tex"
        atomic_write(template_path, (template if "%%JOBBOT_CONTENT%%" in template else TEMPLATE).encode())
        save_json(folder / "profile.json", draft["profile"])
        save_json(folder / "documents.json", draft["manifest"])
        prefs = draft["work_preferences"]
        regions = list(dict.fromkeys(p["region"] for p in prefs if p["region"].lower() != "worldwide"))
        sources = [SourceConfig(name="Arbeitnow", kind="arbeitnow", enabled=True, max_pages=3)]
        if any(p["mode"] == "remote" for p in prefs):
            sources.append(SourceConfig(name="Himalayas", kind="himalayas", enabled=True, max_pages=3))
        for region in dict.fromkeys(p["region"] for p in prefs if p["mode"] != "remote"):
            for role in draft["roles"]:
                query = urlencode({"location": region, "term": role})
                sources.append(SourceConfig(name=f"jobs.ch {region} {role}", kind="jsonld", enabled=True,
                    url="https://www.jobs.ch/en/vacancies/?" + query,
                    link_selector='a[href*="/vacancies/detail/"]', max_pages=25))
        base = draft["folder"]
        setup = {"paths": {"profile": f"{base}/profile.json", "documents": f"{base}/documents.json",
                           "cv_template": f"{base}/cv/base.tex"},
                 "search": {"work_preferences": prefs, "regions": regions, "roles": draft["roles"],
                            "prioritize_roles": True, "excluded_roles": draft["excluded_roles"],
                            "employment_types": draft["employment_types"]},
                 "ai": {"enabled": draft["provider"] != "offline",
                        "provider": "chatgpt" if draft["provider"] == "chatgpt" else "api"},
                 "applications": {"mode": mode, "greenhouse_forms": True}, "sources": [s.model_dump() for s in sources] + draft["boards"]}
        if draft.get("use_original"):
            setup["paths"]["original_cv_pdf"] = f"{base}/original.pdf"
        save_json(self.workspace.setup_file, setup)
        self.workspace.reload()
