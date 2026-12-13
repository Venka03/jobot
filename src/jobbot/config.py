from __future__ import annotations

import json
import os
import tempfile
import tomllib
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from pydantic import Field, field_validator

from .models import DocumentManifest, Model, Profile


class BotConfig(Model):
    daily_report_hour: int | None = Field(default=None, ge=0, le=23)
    poll_interval_seconds: int = Field(default=3600, ge=60)
    max_applications_per_day: int = Field(default=5, ge=1)
    max_jobs_per_scan: int = Field(default=100, ge=1, le=1000)
    timezone: str = "Europe/Zurich"

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, value: str) -> str:
        ZoneInfo(value)
        return value


class Paths(Model):
    profile: str = "personal/profile.json"
    documents: str = "personal/documents.json"
    cv_template: str = "personal/cv/base.tex"
    original_cv_pdf: str = ""
    database: str = "data/jobbot.sqlite3"
    output: str = "output"


class WorkPreference(Model):
    mode: Literal["onsite", "hybrid", "remote", "local"]
    region: str = Field(min_length=1)


class SearchConfig(Model):
    work_preferences: list[WorkPreference] = Field(default_factory=list)
    employment_types: list[str] = Field(default_factory=list)
    prioritize_roles: bool = False
    match_responsibilities: bool = False
    excluded_roles: list[str] = Field(default_factory=list)
    regions: list[str] = Field(default_factory=lambda: ["Zurich", "Zürich", "Zuerich"])
    roles: list[str] = Field(default_factory=list)
    keywords: list[str] = Field(default_factory=list)
    exclude_keywords: list[str] = Field(default_factory=list)
    exclude_companies: list[str] = Field(default_factory=list)
    include_remote: bool = False
    min_score: float = Field(default=0.35, ge=0, le=1)
    max_age_days: int = Field(default=30, ge=1)


class ApplicationsConfig(Model):
    greenhouse_forms: bool = False
    adaptive_forms: bool = False
    mode: Literal["dry_run", "review", "auto"] = "dry_run"
    require_phone: bool = False
    pdf_engine: Literal["auto", "pdflatex", "tectonic", "reportlab"] = "auto"
    required_document_kinds: list[str] = Field(default_factory=list)


class AIConfig(Model):
    provider: Literal["api", "chatgpt"] = "api"
    enabled: bool = False
    timeout_seconds: int = Field(default=60, ge=1, le=180)
    max_calls_per_scan: int = Field(default=10, ge=1, le=100)
    letter_language: str = "English"


class SourceConfig(Model):
    name: str
    kind: Literal["greenhouse", "lever", "jsonld", "rss", "arbeitnow", "himalayas", "linkedin",
                  "personio", "bmw", "siemens", "mtu", "allianz", "sap"]
    enabled: bool = False
    board: str = ""
    employer_boards: bool = False
    lever_region: Literal["global", "eu"] = "global"
    url: str = ""
    link_selector: str = ""
    max_pages: int = Field(default=25, ge=1, le=200)
    company: str = ""
    location: str = ""


class Route(Model):
    name: str
    enabled: bool = False
    host: str
    kind: Literal["email", "browser"]
    recipient: str = ""
    form_selector: str = "form"
    submit_selector: str = "button[type='submit']"
    success_selector: str = ""
    success_url_contains: str = ""
    headless: bool = True
    adaptive: bool = False
    match_document_labels: bool = False
    fields: dict[str, str] = Field(default_factory=dict)
    files: dict[str, str] = Field(default_factory=dict)
    # Checkbox/radio selectors must be explicitly chosen by the owner.
    checks: dict[str, bool] = Field(default_factory=dict)
    selects: dict[str, str] = Field(default_factory=dict)

    @field_validator("host")
    @classmethod
    def hostname_only(cls, value: str) -> str:
        if not value or any(c in value for c in "/:@* "):
            raise ValueError("route.host must be an exact hostname without wildcards")
        return value.lower()


class Config(Model):
    bot: BotConfig = Field(default_factory=BotConfig)
    paths: Paths = Field(default_factory=Paths)
    search: SearchConfig = Field(default_factory=SearchConfig)
    applications: ApplicationsConfig = Field(default_factory=ApplicationsConfig)
    ai: AIConfig = Field(default_factory=AIConfig)
    sources: list[SourceConfig] = Field(default_factory=list)
    routes: list[Route] = Field(default_factory=list)


def atomic_write(path: Path, data: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temp = Path(handle.name)
        try:
            handle.write(data)
        except BaseException:
            handle.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


class Workspace:
    def __init__(self, config_path: str | Path = "config.toml"):
        self.config_path = Path(config_path).resolve()
        self.root = self.config_path.parent
        load_dotenv(self.root / ".env", override=False)
        self.setup_file = self.path("personal/jobbot-setup.json")
        self.reload()

    def reload(self):
        raw = tomllib.loads(self.config_path.read_text(encoding="utf-8"))
        if self.setup_file.is_file():
            setup = json.loads(self.setup_file.read_text(encoding="utf-8"))
            for section in ("paths", "search", "ai", "applications"):
                raw.setdefault(section, {}).update(setup[section])
            raw.setdefault("sources", []).extend(setup["sources"])
        self.config = Config.model_validate(raw)

    def path(self, name: str) -> Path:
        path = (self.root / name).resolve()
        if not path.is_relative_to(self.root):
            raise ValueError(f"Path must be inside workspace: {name}")
        return path

    def profile(self) -> Profile:
        return Profile.model_validate_json(self.path(self.config.paths.profile).read_text(encoding="utf-8"))

    def manifest(self) -> DocumentManifest:
        return DocumentManifest.model_validate_json(
            self.path(self.config.paths.documents).read_text(encoding="utf-8")
        )

    def linkedin_status(self) -> str:
        if not any(s.enabled and s.kind == "linkedin" for s in self.config.sources):
            return "off"
        return "enabled via TheirStack" if os.environ.get("THEIRSTACK_API_KEY", "").strip() else "waiting for THEIRSTACK_API_KEY"

    def readiness(self) -> list[str]:
        problems = self.profile().readiness(self.config.applications.require_phone)
        if not self.config.search.roles:
            problems.append("search.roles is empty")
        if not any(source.enabled and (source.kind != "linkedin" or os.environ.get("THEIRSTACK_API_KEY", "").strip())
                   for source in self.config.sources):
            problems.append("no job sources enabled")
        if not (self.config.applications.greenhouse_forms or self.config.applications.adaptive_forms
                or any(route.enabled for route in self.config.routes)):
            problems.append("no application routes enabled")
        return problems

