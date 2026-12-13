from __future__ import annotations

import hashlib
import re
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator


def normalized(value: str) -> str:
    value = value.casefold().replace("ü", "ue").replace("ä", "ae").replace("ö", "oe")
    return "".join(c for c in unicodedata.normalize("NFKD", value) if not unicodedata.combining(c))


def canonical_url(value: str) -> str:
    parts = urlsplit(value)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if not k.lower().startswith("utm_") and k.lower() not in {"source", "ref", "trk", "gh_src"}]
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path.rstrip("/"),
                       urlencode(sorted(query)), ""))


def require_https(value: str) -> str:
    parts = urlsplit(value)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
        raise ValueError("A public HTTPS URL without embedded credentials is required")
    return value


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Fact(Model):
    id: str = Field(pattern=r"^[A-Za-z0-9_-]+$")
    category: str = "Experience"
    text: str
    tags: list[str] = Field(default_factory=list)
    verified: bool = False


class Profile(Model):
    is_placeholder: bool = True
    full_name: str = ""
    email: str = ""
    phone: str = ""
    city: str = ""
    links: list[str] = Field(default_factory=list)
    facts: list[Fact] = Field(default_factory=list)
    answers: dict[str, str] = Field(default_factory=dict)

    @field_validator("facts")
    @classmethod
    def unique_facts(cls, facts: list[Fact]) -> list[Fact]:
        if len({fact.id for fact in facts}) != len(facts):
            raise ValueError("Fact IDs must be unique")
        return facts

    def readiness(self, require_phone: bool = False) -> list[str]:
        issues = []
        if self.is_placeholder:
            issues.append("profile.is_placeholder is still true")
        if not self.full_name.strip() or "REPLACE_" in self.full_name.upper():
            issues.append("full name is missing")
        if not re.fullmatch(r"[^\s@<>]+@[^\s@<>]+\.[^\s@<>]+", self.email):
            issues.append("a valid applicant email is missing")
        if require_phone and not self.phone.strip():
            issues.append("phone number is missing")
        if not any(f.verified and f.text.strip() and "REPLACE_" not in f.text.upper() for f in self.facts):
            issues.append("no verified CV facts")
        return issues


class Document(Model):
    kind: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    path: str
    description: str = ""
    enabled: bool = False
    always_attach: bool = False
    required: bool = False
    keywords: list[str] = Field(default_factory=list)


class DocumentManifest(Model):
    documents: list[Document] = Field(default_factory=list)

    @field_validator("documents")
    @classmethod
    def unique_kinds(cls, docs: list[Document]) -> list[Document]:
        if len({doc.kind for doc in docs}) != len(docs):
            raise ValueError("Document kinds must be unique")
        if any(doc.kind in {"cv", "motivation_letter"} for doc in docs):
            raise ValueError("cv and motivation_letter are reserved document kinds")
        return docs


class Job(Model):
    source: str
    external_id: str = ""
    title: str
    company: str
    location: str
    url: str
    apply_url: str = ""
    easy_apply: bool = False
    description: str
    published_at: datetime | None = None
    expires_at: datetime | None = None
    remote: bool = False
    workplace: str = ""
    employment: str = ""

    @field_validator("url", "apply_url")
    @classmethod
    def valid_url(cls, value: str) -> str:
        return require_https(value) if value else value

    @property
    def id(self) -> str:
        return hashlib.sha256(canonical_url(self.apply_url or self.url).encode()).hexdigest()[:12]

    @property
    def text(self) -> str:
        return f"{self.title}\n{self.company}\n{self.location}\n{self.description}"


class Match(Model):
    eligible: bool
    score: float = Field(ge=0, le=1)
    reasons: list[str]


class InputRequest(Model):
    kind: Literal["question", "field", "upload", "manual", "link"]
    question: str
    reference: str = ""
    choices: list[str] = Field(default_factory=list)


class TailoringPlan(Model):
    fact_ids: list[str]
    motivation: str = Field(max_length=1000)
    required_document_kinds: list[str]
    missing_information: list[str]


class Artifact(Model):
    kind: str
    path: str
    sha256: str

    @classmethod
    def from_file(cls, kind: str, path: Path) -> Artifact:
        return cls(kind=kind, path=str(path.resolve()), sha256=hashlib.sha256(path.read_bytes()).hexdigest())


class Packet(Model):
    manual_only: bool = False
    inline_letter: bool = False
    directory: str
    attachments: list[Artifact]
    plan: TailoringPlan
    letter_text: str
    warnings: list[str] = Field(default_factory=list)

    def verify(self) -> None:
        for item in self.attachments:
            path = Path(item.path)
            if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != item.sha256:
                raise ValueError(f"Attachment changed or disappeared: {path.name}; prepare again")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)

