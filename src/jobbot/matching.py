from __future__ import annotations

import re
from datetime import timedelta

from .config import SearchConfig
from .models import Job, Match, Profile, as_utc, normalized, utcnow


def contains(text: str, phrase: str) -> bool:
    return bool(re.search(r"(?<!\w)" + re.escape(normalized(phrase)) + r"(?!\w)", normalized(text)))


def match_job(job: Job, profile: Profile, prefs: SearchConfig) -> Match:
    now = utcnow()
    failures = []
    if job.expires_at and as_utc(job.expires_at) < now:
        failures.append("offer has expired")
    if job.published_at and as_utc(job.published_at) < now - timedelta(days=prefs.max_age_days):
        failures.append("offer is older than the configured limit")
    if not any(contains(job.location, region) for region in prefs.regions):
        if not (prefs.include_remote and job.remote):
            failures.append("outside configured regions")
    if any(contains(job.company, company) for company in prefs.exclude_companies):
        failures.append("excluded company")
    if any(contains(job.text, term) for term in prefs.exclude_keywords):
        failures.append("excluded keyword")
    role_match = any(contains(job.title, role) for role in prefs.roles)
    if prefs.roles and not role_match:
        failures.append("title does not match configured roles")
    if failures:
        return Match(eligible=False, score=0, reasons=failures)

    tags = {tag for fact in profile.facts if fact.verified for tag in fact.tags if tag.strip()}
    terms = set(prefs.keywords) | tags
    hits = sorted(term for term in terms if contains(job.text, term))
    overlap = len(hits) / len(terms) if terms else 0
    score = round(min(1, (0.65 if role_match else 0.25) + 0.35 * overlap), 3)
    reasons = [f"region: {job.location}"]
    if role_match:
        reasons.append("matching role title")
    if hits:
        reasons.append("matching terms: " + ", ".join(hits))
    if not prefs.roles:
        reasons.append("role preferences are placeholders; live submission is blocked")
    return Match(eligible=score >= prefs.min_score, score=score, reasons=reasons)

