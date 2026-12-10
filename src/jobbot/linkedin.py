"""Discover indexed LinkedIn vacancies through TheirStack's job search API."""
from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime, timedelta
from urllib.parse import urlsplit

import httpx

from .config import SearchConfig, SourceConfig
from .matching import EMPLOYMENT, REGION_ALIASES, region_matches
from .models import Job, utcnow
from .sources import date, plain, public_url
from .store import Store

ENDPOINT = "https://api.theirstack.com/v1/jobs/search"
PAGE_SIZE = 10


class LinkedInSearchError(ValueError):
    """Owner-facing diagnostic. Never include request headers or provider response bodies."""


def posting_url(value: str) -> str:
    if not value:
        return ""
    parts = urlsplit(value)
    host = parts.hostname or ""
    if (parts.scheme != "https" or parts.username or parts.password
            or not (host == "linkedin.com" or host.endswith(".linkedin.com"))):
        return ""
    match = re.fullmatch(r"/(?:comm/)?jobs/view/(?:[^/]+-)?([0-9]+)/?", parts.path)
    return f"https://www.linkedin.com/jobs/view/{match[1]}/" if match else ""


def indexed_job(row: dict, source: str) -> Job | None:
    if row.get("closed_at") or row.get("has_blurred_data"):
        return None
    url = posting_url(row.get("source_url")) or posting_url(row.get("url"))
    title = row.get("job_title")
    company = (row.get("company_object") or {}).get("name") or row.get("company")
    description = plain(row.get("description") or "")[:60000]
    if not all((url, title, company, description)):
        return None
    locations = [place.get("display_name") for place in row.get("locations") or []]
    locations.extend((row.get("location"), row.get("long_location"), row.get("country")))
    apply_url = ""
    if not row.get("easy_apply"):
        for candidate in (row.get("final_url"), row.get("url")):
            if not candidate:
                continue
            try:
                public_url(candidate)
                target = urlsplit(candidate)
            except ValueError:
                continue
            if (target.hostname != "linkedin.com" and not target.hostname.endswith(".linkedin.com")
                    and target.path.strip("/")):
                apply_url = candidate
                break
    return Job(source=source, external_id=url.split("/")[-2], url=url, apply_url=apply_url,
               title=title, company=company, location="; ".join(dict.fromkeys(filter(None, locations))),
               description=description, published_at=date(row.get("date_posted")),
               employment=" ".join(row.get("employment_statuses") or []).replace("_", " "),
               remote=row.get("remote") is True, workplace="hybrid" if row.get("hybrid") else "")


def search_filters(prefs: SearchConfig) -> list[dict]:
    base = {"url_domain_or": ["linkedin.com"], "is_closed": False,
            "job_title_pattern_or": [re.escape(role) for role in prefs.roles]}
    groups: dict[str, set[str]] = {}
    if prefs.work_preferences:
        for preference in prefs.work_preferences:
            group = "remote" if preference.mode == "remote" else "local"
            groups.setdefault(group, set()).add(preference.region)
    else:
        groups["local"] = set(prefs.regions)
        if prefs.include_remote:
            groups["remote"] = {"Worldwide"}
    queries = []
    for group, regions in groups.items():
        query = dict(base)
        if group == "remote":
            query["remote"] = True
        if regions and not any(region.casefold() == "worldwide" for region in regions):
            aliases = {alias for synonyms in REGION_ALIASES for alias in synonyms
                       if any(region_matches(alias, region) for region in regions)}
            query["job_location_pattern_or"] = sorted(re.escape(region) for region in regions | aliases)
        student_types = set(prefs.employment_types)
        if student_types and student_types <= {"working student", "internship"}:
            # TheirStack has an internship commitment, but no working-student commitment.
            # Also search student titles to catch listings labelled part_time or full_time.
            terms = [re.escape(term) for kind in sorted(student_types) for term in EMPLOYMENT[kind]]
            queries.append({**query, "job_title_pattern_and": [r"\b(?:" + "|".join(terms) + r")\b"]})
            if "internship" in student_types:
                queries.append({**query, "employment_statuses_or": ["internship"]})
        else:
            queries.append(query)
    return queries


async def discover_linkedin(source: SourceConfig, prefs: SearchConfig, store: Store, client: httpx.AsyncClient):
    key = os.environ.get("THEIRSTACK_API_KEY", "").strip()
    if not key or not prefs.roles:
        return
    queries = search_filters(prefs)
    per_query, extra = divmod(PAGE_SIZE, len(queries))
    for index, filters in enumerate(queries):
        await fetch_page(source, prefs, store, client, key, filters, per_query + int(index < extra))


async def fetch_page(source: SourceConfig, prefs: SearchConfig, store: Store, client: httpx.AsyncClient,
                     key: str, filters: dict, limit: int):
    signature = hashlib.sha256(json.dumps([filters, prefs.max_age_days, limit], sort_keys=True).encode()).hexdigest()
    group = "remote" if filters.get("remote") else "local"
    kind = "internships" if "employment_statuses_or" in filters else "titles"
    setting = f"linkedin_search:{source.name}:{group}:{kind}"
    state = json.loads(store.setting(setting, "{}"))
    now = utcnow()
    if state.get("signature") != signature:
        state = {"signature": signature, "since": (now - timedelta(days=prefs.max_age_days)).isoformat()}
    # Freeze this search window while paging. Restarted scans resume only after the last stored page.
    end = state.get("end") or now.isoformat()
    offset = state.get("offset", 0)
    payload = {**filters, "limit": limit, "offset": offset, "include_total_results": True,
               "discovered_at_gte": state["since"], "discovered_at_lte": end,
               "posted_at_gte": (datetime.fromisoformat(end) - timedelta(days=prefs.max_age_days)).date().isoformat()}
    response = await client.post(ENDPOINT, json=payload, headers={"Authorization": f"Bearer {key}"},
                                 follow_redirects=False)
    if response.status_code in {401, 403, 402, 429}:
        raise LinkedInSearchError(f"LinkedIn discovery: TheirStack returned HTTP {response.status_code}. "
                                  "Check the local THEIRSTACK_API_KEY, provider credits and rate limit.")
    response.raise_for_status()
    body = response.json()
    rows = body["data"]
    if not isinstance(rows, list):
        raise LinkedInSearchError("LinkedIn discovery: unexpected TheirStack search response.")
    for row in rows:
        try:
            job = indexed_job(row, source.name)
        except (ValueError, TypeError, AttributeError):
            continue
        if job:
            store.add(job)
    metadata = body.get("metadata") or {}
    truncated = metadata.get("truncated_results")
    next_offset = offset + len(rows)
    total = metadata.get("total_results")
    if truncated or (len(rows) == limit and (total is None or next_offset < total)):
        state.update(end=end, offset=next_offset)
    else:
        state = {"signature": signature, "since": end}
    store.set_setting(setting, json.dumps(state))
    if truncated:
        raise LinkedInSearchError("LinkedIn discovery: TheirStack truncated results. Check your provider credits.")
