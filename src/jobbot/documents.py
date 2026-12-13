from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
from collections import OrderedDict
from pathlib import Path
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer

from .config import Workspace
from .models import Artifact, DocumentManifest, Job, Packet, Profile, TailoringPlan, utcnow
from .tailoring import verified_facts


class MissingInformation(ValueError):
    pass


def input_fingerprint(workspace: Workspace, profile: Profile) -> str:
    # Browser-only answers never enter the tailoring prompt or the generated documents.
    profile = profile.model_copy(update={"answers": {k: v for k, v in profile.answers.items()
                                                     if not k.startswith("form_")}})
    digest = hashlib.sha256(profile.model_dump_json().encode())
    digest.update(workspace.manifest().model_dump_json().encode())
    digest.update(str(workspace.config.applications.model_dump()).encode())
    original = workspace.config.paths.original_cv_pdf
    if original:
        digest.update(workspace.path(original).read_bytes())
    template = workspace.path(workspace.config.paths.cv_template)
    for asset in sorted(template.parent.rglob("*")):
        if asset.is_file():
            digest.update(str(asset.relative_to(template.parent)).encode())
            digest.update(asset.read_bytes())
    return digest.hexdigest()


def latex_escape(value: str) -> str:
    mapping = {"\\": r"\textbackslash{}", "&": r"\&", "%": r"\%", "$": r"\$",
               "#": r"\#", "_": r"\_", "{": r"\{", "}": r"\}",
               "~": r"\textasciitilde{}", "^": r"\textasciicircum{}"}
    return "".join(mapping.get(char, char) for char in value)


def pdf_font() -> str:
    # Use a Unicode font when available, with portable fallbacks.
    for path in [Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts/arial.ttf",
                 Path("/System/Library/Fonts/Supplemental/Arial.ttf"),
                 Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")]:
        if path.is_file():
            if "JobBotSans" not in pdfmetrics.getRegisteredFontNames():
                pdfmetrics.registerFont(TTFont("JobBotSans", str(path)))
            return "JobBotSans"
    return "Helvetica"


def plain_pdf(path: Path, title: str, subtitle: str, paragraphs: list[tuple[str, str]]):
    font = pdf_font()
    heading = ParagraphStyle("JobBotTitle", fontName=font, fontSize=20, leading=26,
                             spaceAfter=8, textColor=colors.HexColor("#172b4d"))
    body = ParagraphStyle("JobBotBody", fontName=font, fontSize=10.5, leading=15,
                          alignment=TA_LEFT, spaceAfter=9)
    section = ParagraphStyle("JobBotSection", parent=body, fontSize=12, leading=17,
                             textColor=colors.HexColor("#172b4d"), spaceBefore=9)
    story = [Paragraph(escape(title), heading), Paragraph(escape(subtitle), body), Spacer(1, 5 * mm)]
    for kind, text in paragraphs:
        story.append(Paragraph(escape(text).replace("\n", "<br/>"), section if kind == "heading" else body))
    SimpleDocTemplate(str(path), pagesize=A4, rightMargin=20 * mm, leftMargin=20 * mm,
                      topMargin=18 * mm, bottomMargin=18 * mm,
                      title=title, author="JobBot").build(story)


def compile_latex(source: Path, engine: str) -> bool:
    if engine == "reportlab":
        return False
    binary = shutil.which("pdflatex") or shutil.which("tectonic") if engine == "auto" else shutil.which(engine)
    if not binary:
        if engine == "auto":
            return False
        raise MissingInformation(f"LaTeX compiler {engine} is not installed")
    if Path(binary).stem.lower() == "tectonic":
        command = [binary, "--untrusted", "--keep-logs", "--outdir", str(source.parent), str(source)]
    else:
        command = [binary, "-no-shell-escape", "-interaction=nonstopmode", "-halt-on-error", source.name]
    environment = dict(os.environ, openin_any="p", openout_any="p")
    try:
        result = subprocess.run(command, cwd=source.parent, env=environment, capture_output=True,
                                timeout=60, check=False)
    except subprocess.TimeoutExpired as exc:
        raise MissingInformation("LaTeX compilation timed out; check packages and compiler setup") from exc
    if result.returncode or not source.with_suffix(".pdf").is_file():
        (source.parent / "compiler-output.txt").write_bytes(result.stdout + result.stderr)
        raise MissingInformation(f"LaTeX compilation failed; see {source.parent / 'compiler-output.txt'}")
    return True


def select_attachments(workspace: Workspace, manifest: DocumentManifest,
                       required: set[str]) -> list[tuple[str, Path]]:
    selected = []
    catalog = {doc.kind: doc for doc in manifest.documents}
    required -= {"cv", "motivation_letter"}
    required |= {doc.kind for doc in manifest.documents if doc.required}
    for kind in sorted(required):
        if kind not in catalog or not catalog[kind].enabled:
            raise MissingInformation(f"Required attachment '{kind}' is not enabled. Upload the file in Telegram with caption /attach JOB_ID {kind}")
    for doc in manifest.documents:
        if not doc.enabled or not (doc.always_attach or doc.kind in required):
            continue
        path = workspace.path(doc.path)
        if not path.is_file():
            raise MissingInformation(f"Attachment is missing: {doc.path}. Upload it with caption /attach JOB_ID {doc.kind}")
        if path.suffix.lower() not in {".pdf", ".docx", ".png", ".jpg", ".jpeg"}:
            raise MissingInformation(f"Unsupported attachment type: {path.name}")
        if path.stat().st_size > 15_000_000:
            raise MissingInformation(f"Attachment is larger than 15 MB: {path.name}")
        selected.append((doc.kind, path))
    return selected


def prepare_packet(workspace: Workspace, job_id: str, job: Job, profile: Profile,
                   manifest: DocumentManifest, plan: TailoringPlan, *, manual=False) -> Packet:
    issues = profile.readiness(workspace.config.applications.require_phone)
    issues.extend(plan.missing_information)
    if issues:
        raise MissingInformation("; ".join(issues))
    facts_by_id = {fact.id: fact for fact in verified_facts(profile)}
    if not plan.fact_ids or not set(plan.fact_ids) <= facts_by_id.keys():
        raise MissingInformation("Selected CV facts are missing or unverified")
    required = set(plan.required_document_kinds + workspace.config.applications.required_document_kinds)
    warnings = []
    if manual:
        required |= {d.kind for d in manifest.documents if d.required or d.always_attach}
        available = [d for d in manifest.documents if d.enabled and workspace.path(d.path).is_file()]
        missing = required - {"cv", "motivation_letter"} - {d.kind for d in available}
        if missing:
            warnings.append("Attach these missing documents yourself before submitting: " + ", ".join(sorted(missing)))
        required -= missing
        manifest = DocumentManifest(documents=available)
    extra = select_attachments(workspace, manifest, required)
    # Separate versions preserve the exact documents used for previous attempts.
    version = utcnow().strftime("%Y%m%dT%H%M%S%f")
    directory = workspace.path(workspace.config.paths.output) / job_id / version
    directory.mkdir(parents=True)
    latex_dir = directory / "latex"
    latex_dir.mkdir()
    template = workspace.path(workspace.config.paths.cv_template)
    for asset in template.parent.rglob("*"):
        if asset.is_file():
            resolved = asset.resolve()
            if not resolved.is_relative_to(template.parent.resolve()):
                raise MissingInformation("LaTeX assets must remain inside the CV directory")
            if asset.stat().st_size > 20_000_000:
                raise MissingInformation(f"LaTeX asset exceeds 20 MB: {asset.name}")
            destination = latex_dir / asset.relative_to(template.parent)
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(asset, destination)
    content = template.read_text(encoding="utf-8")
    groups: dict[str, list[str]] = OrderedDict()
    for fact_id in plan.fact_ids:
        fact = facts_by_id[fact_id]
        groups.setdefault(fact.category, []).append(fact.text)
    tailored = "\n".join(
        r"\section*{" + latex_escape(category) + "}\n\\begin{itemize}\n" +
        "\n".join(r"\item " + latex_escape(text) for text in texts) + "\n\\end{itemize}"
        for category, texts in groups.items()
    )
    if "%%JOBBOT_CONTENT%%" not in content:
        warnings.append("CV has no %%JOBBOT_CONTENT%% marker; original LaTeX content was preserved")
    contact = " | ".join(value for value in [profile.email, profile.phone, profile.city, *profile.links] if value)
    content = content.replace("%%JOBBOT_NAME%%", latex_escape(profile.full_name))
    content = content.replace("%%JOBBOT_CONTACT%%", latex_escape(contact))
    content = content.replace("%%JOBBOT_CONTENT%%", tailored)
    cv_source = latex_dir / "jobbot_cv.tex"
    cv_source.write_text(content, encoding="utf-8")
    cv = directory / "cv.pdf"
    original = workspace.config.paths.original_cv_pdf
    if original and plan.fact_ids == list(facts_by_id) and not any(k.startswith("reply_") for k in facts_by_id):
        shutil.copyfile(workspace.path(original), cv)
        warnings.append("Used your approved original PDF; the selected CV facts and their order are unchanged.")
    elif compile_latex(cv_source, workspace.config.applications.pdf_engine):
        shutil.copyfile(cv_source.with_suffix(".pdf"), cv)
    else:
        warnings.append("Plain PDF renderer used; LaTeX source retained in latex/jobbot_cv.tex")
        paragraphs = []
        for category, texts in groups.items():
            paragraphs.append(("heading", category))
            paragraphs.extend(("body", text) for text in texts)
        plain_pdf(cv, profile.full_name, contact, paragraphs)

    # Every biographical claim below is a verbatim verified fact, not model prose.
    fact_paragraphs = [facts_by_id[fact_id].text for fact_id in plan.fact_ids[:5]]
    letter_paragraphs = [f"Application: {job.title}", "Dear Hiring Team,", plan.motivation,
                         *fact_paragraphs,
                         "Thank you for considering my application. I would be pleased to discuss the role.",
                         "Kind regards,\n" + profile.full_name]
    letter_text = "\n\n".join(letter_paragraphs)
    (directory / "motivation_letter.txt").write_text(letter_text, encoding="utf-8")
    letter_pdf = directory / "motivation_letter.pdf"
    plain_pdf(letter_pdf, profile.full_name, f"{profile.email} | {job.company}",
              [("body", paragraph) for paragraph in letter_paragraphs])
    letter_source = (r"\documentclass[11pt,a4paper]{article}" "\n"
                     r"\usepackage[utf8]{inputenc}\usepackage[T1]{fontenc}" "\n"
                     r"\usepackage[margin=22mm]{geometry}\setlength{\parindent}{0pt}" "\n"
                     r"\begin{document}" "\n" +
                     "\n\n".join(latex_escape(p).replace("\n", r"\\") for p in letter_paragraphs) +
                     "\n" + r"\end{document}")
    (directory / "motivation_letter.tex").write_text(letter_source, encoding="utf-8")
    attachments = [Artifact.from_file("cv", cv), Artifact.from_file("motivation_letter", letter_pdf)]
    for kind, original in extra:
        target = directory / f"{kind}{original.suffix.lower()}"
        if target.exists():
            raise MissingInformation("Attachment kind conflicts with a generated document")
        shutil.copyfile(original, target)
        attachments.append(Artifact.from_file(kind, target))
    packet = Packet(directory=str(directory), attachments=attachments, plan=plan, manual_only=manual,
                    letter_text=letter_text, warnings=warnings)
    (directory / "packet.json").write_text(packet.model_dump_json(indent=2), encoding="utf-8")
    (directory / "job.json").write_text(job.model_dump_json(indent=2), encoding="utf-8")
    (directory / "inputs.sha256").write_text(input_fingerprint(workspace, profile), encoding="utf-8")
    return packet

