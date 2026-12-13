from __future__ import annotations

import re
from datetime import timedelta

from .config import SearchConfig
from .languages import language_mismatch
from .models import Job, Match, Profile, as_utc, normalized, utcnow
from .titles import duty_match, role_rank


def contains(text: str, phrase: str) -> bool:
    return bool(re.search(r"(?<!\w)" + re.escape(normalized(phrase)) + r"(?!\w)", normalized(text)))


EMPLOYMENT = {
    "internship": ("intern", "internship", "praktikum", "praktikant", "praktikantin",
                   "praktikanten", "pflichtpraktikum", "fachpraktikum", "praxissemester"),
    "working student": ("working student", "workingstudent", "werkstudent", "werkstudentin",
                        "werkstudenten", "werkstudentinnen", "werkstudierende", "werkstudierender",
                        "werkstudententätigkeit", "studentische hilfskraft"),
    "full time": ("full time", "fulltime", "vollzeit", "100%"),
    "part time": ("part time", "parttime", "teilzeit"),
    "contract": ("contract", "contractor", "freelance", "befristet"),
}
REGION_ALIASES = (("Zürich", "Zurich", "Zuerich"), ("Munich", "München", "Muenchen"))
_EMPLOYMENT_PATTERNS = {
    kind: re.compile(r"(?<!\w)(?:" + "|".join(re.escape(normalized(t)) for t in terms) + r")(?!\w)")
    for kind, terms in EMPLOYMENT.items()
}


def region_matches(location: str, region: str) -> bool:
    aliases = next((group for group in REGION_ALIASES if normalized(region) in
                    {normalized(name) for name in group}), (region,))
    return any(contains(location, name) for name in aliases)


def employment_types(job: Job) -> set[str]:
    def detect(value):
        text = re.sub(r"[\s_–—-]+", " ", normalized(value))
        return {kind for kind, pattern in _EMPLOYMENT_PATTERNS.items() if pattern.search(text)}
    kinds = detect(job.title + " " + job.employment) or detect(job.description)
    student = kinds & {"internship", "working student"}
    return student or kinds


def work_rank(job: Job, prefs: SearchConfig) -> int:
    text = " ".join((job.workplace, job.title, job.location))
    if contains(text, "hybrid"):
        mode = "hybrid"
    elif job.remote or any(contains(text, word) for word in ("remote", "telecommute", "fully remote")):
        mode = "remote"
    elif any(contains(text, word) for word in ("on-site", "onsite", "on site")):
        mode = "onsite"
    else:
        mode = "unknown"
    if mode == "unknown":
        for candidate, phrases in (("hybrid", ("hybrid working", "hybrid work model", "hybrid work arrangement")),
                                   ("remote", ("fully remote", "100% remote", "remote-only")),
                                   ("onsite", ("fully onsite", "fully on-site", "on-site position"))):
            if any(contains(job.description, phrase) for phrase in phrases):
                mode = candidate
                break
    for rank, preference in enumerate(prefs.work_preferences):
        if preference.mode == "local":
            if mode == "remote":
                continue
        elif mode != preference.mode:
            continue
        if preference.region.casefold() == "worldwide":
            if mode == "remote" and any(contains(job.location, term) for term in
                                        ("worldwide", "anywhere in the world", "global remote")):
                return rank
        elif region_matches(job.location, preference.region):
            return rank
    return len(prefs.work_preferences)


def match_job(job: Job, profile: Profile, prefs: SearchConfig) -> Match:
    now = utcnow()
    failures = []
    if job.expires_at and as_utc(job.expires_at) < now:
        failures.append("offer has expired")
    if job.published_at and as_utc(job.published_at) < now - timedelta(days=prefs.max_age_days):
        failures.append("offer is older than the configured limit")
    if prefs.employment_types and not employment_types(job).intersection(prefs.employment_types):
        failures.append("employment type does not match")
    if prefs.excluded_roles and role_rank(job.title, prefs.excluded_roles) is not None:
        failures.append("excluded role")
    location_rank = work_rank(job, prefs)
    if prefs.work_preferences:
        if location_rank == len(prefs.work_preferences):
            failures.append("outside preferred locations or work arrangements")
    elif not any(contains(job.location, region) for region in prefs.regions):
        if not (prefs.include_remote and job.remote):
            failures.append("outside configured regions")
    if any(contains(job.company, company) for company in prefs.exclude_companies):
        failures.append("excluded company")
    if any(contains(job.text, term) for term in prefs.exclude_keywords):
        failures.append("excluded keyword")
    role_index = role_rank(job.title, prefs.roles)
    duties = None
    if prefs.match_responsibilities and not failures and prefs.roles and role_index is None:
        duties = duty_match(job.title, job.description, prefs.roles, prefs.excluded_roles, profile.facts)
        if duties:
            role_index = duties[0]
    role_match = role_index is not None
    if prefs.roles and not role_match:
        failures.append("title does not match configured roles")
    if not failures and (reason := language_mismatch(job, profile)):
        failures.append(reason)
    if failures:
        return Match(eligible=False, score=0, reasons=failures)

    tags = {tag for fact in profile.facts if fact.verified for tag in fact.tags if tag.strip()}
    terms = set(prefs.keywords) | tags
    hits = sorted(term for term in terms if contains(job.text, term))
    overlap = len(hits) / len(terms) if terms else 0
    score = round(min(1, (0.65 if role_match else 0.25) + 0.35 * overlap), 3)
    reasons = [f"region: {job.location}"]
    if prefs.prioritize_roles and role_index is not None:
        role_weight = 1 - role_index / len(prefs.roles)
        place_weight = 1 - location_rank / max(1, len(prefs.work_preferences))
        score = round(0.65 * score + 0.22 * role_weight + 0.13 * place_weight, 3)
        reasons.append(f"role priority {role_index + 1}, location priority {location_rank + 1}")
    if duties:
        score = round(score * 0.87, 3)
        reasons.append(f"matching duties for {duties[1]} with verified skills {', '.join(duties[2])}")
    elif role_match:
        reasons.append("matching role title")
    if hits:
        reasons.append("matching terms: " + ", ".join(hits))
    if not prefs.roles:
        reasons.append("role preferences are placeholders; live submission is blocked")
    return Match(eligible=score >= prefs.min_score, score=score, reasons=reasons)

