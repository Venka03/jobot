import json

import httpx
import pytest

from jobbot.applications import route_for
from jobbot.config import SearchConfig, SourceConfig
from jobbot.engine import Engine
from jobbot.linkedin import LinkedInSearchError, discover_linkedin, indexed_job, search_filters
from jobbot.matching import match_job
from jobbot.models import Job
from jobbot.store import Store

SOURCE = SourceConfig(name="LinkedIn", kind="linkedin", enabled=True)


def listing(identifier=12345, **updates):
    return {"id": 29, "source_url": f"https://de.linkedin.com/jobs/view/engineering-at-foo-{identifier}?trk=alert",
            "url": f"https://www.linkedin.com/jobs/view/{identifier}/",
            "final_url": "https://job-boards.greenhouse.io/acme/jobs/23?gh_src=tracking",
            "job_title": "Werkstudent Software Engineer", "company": "Acme", "description": "<p>Use Python</p>",
            "locations": [{"display_name": "München, Germany"}], "employment_statuses": ["part_time"],
            **updates}


def test_normalization_matching_and_deduplication(profile, store):
    job = indexed_job(listing(), "LinkedIn")
    assert job.url == "https://www.linkedin.com/jobs/view/12345/"
    assert job.description == "Use Python"
    prefs = SearchConfig(roles=["Software Engineer"], employment_types=["working student"],
                         work_preferences=[{"mode": "local", "region": "Munich"}])
    assert match_job(job, profile, prefs).eligible
    assert route_for(job, [], greenhouse_forms=True).host == "job-boards.greenhouse.io"
    first = store.add(job)
    employer = job.model_copy(update={"source": "Greenhouse", "url": job.apply_url.split("?")[0], "apply_url": ""})
    assert store.add(employer) == first
    assert store.add(indexed_job(listing(source_url="https://linkedin.com/jobs/view/12345/"), "LinkedIn")) == first

    easy = indexed_job(listing(easy_apply=True), "LinkedIn")
    assert not easy.apply_url and route_for(easy, [], greenhouse_forms=True) is None
    assert not indexed_job(listing(closed_at="2026-03-01"), "LinkedIn")
    assert not indexed_job(listing(has_blurred_data=True), "LinkedIn")
    assert not indexed_job(listing(source_url="https://linkedin.com.example.com/jobs/view/12345/",
                                   url="https://www.linkedin.com/company/acme"), "LinkedIn")
    assert not indexed_job(listing(final_url="https://127.0.0.1/apply"), "LinkedIn").apply_url


def test_queries_for_student_internships_and_remote_locations():
    prefs = SearchConfig(roles=["C++", "Software Engineer"], employment_types=["internship", "working student"],
                         work_preferences=[{"mode": "hybrid", "region": "Munich"},
                                           {"mode": "remote", "region": "Germany"}])
    queries = search_filters(prefs)
    assert len(queries) == 4
    local, remote = queries[0], queries[2]
    assert set(local["job_location_pattern_or"]) == {"München", "Munich", "Muenchen"}
    assert "remote" not in local
    assert remote["remote"] and remote["job_location_pattern_or"] == ["Germany"]
    assert "werkstudent" in local["job_title_pattern_and"][0]
    assert queries[1]["employment_statuses_or"] == ["internship"]
    assert local["job_title_pattern_or"][0] == r"C\+\+"


async def test_paginated_scan_retries_same_window_after_error(store, monkeypatch):
    monkeypatch.setenv("THEIRSTACK_API_KEY", "example-key")
    prefs = SearchConfig(roles=["Engineer"])
    calls = []

    async def handler(request):
        assert request.url.host == "api.theirstack.com" and request.method == "POST"
        assert request.headers["authorization"] == "Bearer example-key"
        body = json.loads(request.content)
        assert body["url_domain_or"] == ["linkedin.com"]
        calls.append(body)
        if len(calls) == 2:
            return httpx.Response(429)
        rows = [listing(i, final_url="") for i in range(1000, 1010)] if len(calls) == 1 else []
        return httpx.Response(200, json={"data": rows, "metadata": {"total_results": 11}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await discover_linkedin(SOURCE, prefs, store, client)
        with pytest.raises(LinkedInSearchError, match="429"):
            await discover_linkedin(SOURCE, prefs, store, client)
        await discover_linkedin(SOURCE, prefs, store, client)
        await discover_linkedin(SOURCE, prefs, store, client)
    assert store.summary() == {"new": 10}
    assert [r["offset"] for r in calls] == [0, 10, 10, 0]
    assert calls[2] == calls[1]
    assert calls[3]["discovered_at_gte"] == calls[0]["discovered_at_lte"]


async def test_scan_entry_point_with_and_without_key(workspace, store, monkeypatch):
    monkeypatch.delenv("THEIRSTACK_API_KEY", raising=False)
    workspace.config.sources = [SOURCE]
    calls = []

    async def handler(request):
        calls.append(request)
        return httpx.Response(200, json={"data": [listing()], "metadata": {"total_results": 1}})

    factory = httpx.AsyncClient
    monkeypatch.setattr("jobbot.engine.httpx.AsyncClient",
                        lambda **opts: factory(transport=httpx.MockTransport(handler), **opts))
    engine = Engine(workspace, store)
    assert not await engine.scan() and not calls
    assert "waiting" in workspace.linkedin_status()
    monkeypatch.setenv("THEIRSTACK_API_KEY", "key")
    workspace.config.search = SearchConfig(roles=["Software Engineer"], employment_types=["working student"],
                                           work_preferences=[{"mode": "local", "region": "Munich"}])
    await engine.scan()
    assert len(calls) == 1 and store.summary() == {"dry_run": 1}
    item = Job.model_validate_json(store.list()[0]["payload"])
    assert item.source == "LinkedIn" and item.external_id == "12345"

def test_reopening_existing_database_recognizes_old_employer_url(workspace, job):
    path = workspace.path(workspace.config.paths.database)
    employer = job.model_copy(update={"url": "https://job-boards.greenhouse.io/acme/jobs/23?gh_src=old-feed"})
    old = Store(path)
    try:
        job_id = old.add(employer)
        old.transition(job_id, "submitted")
        old.db.execute("UPDATE urls SET url=? WHERE job_id=?", (employer.url, job_id))
        old.db.execute("DELETE FROM settings WHERE key='gh_src_aliases_indexed'")
    finally:
        old.close()
    reopened = Store(path)
    try:
        assert reopened.add(indexed_job(listing(), "LinkedIn")) == job_id
        assert reopened.summary() == {"submitted": 1}
    finally:
        reopened.close()
