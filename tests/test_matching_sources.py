from datetime import timedelta

import httpx
import pytest

from jobbot.config import SearchConfig, SourceConfig
from jobbot.matching import contains, match_job
from jobbot.models import utcnow
from jobbot.sources import Fetcher, fetch_source, jsonld_jobs, public_url, rss_jobs


def test_matching_region_roles_and_skill_overlap(profile, job):
    result = match_job(job, profile, SearchConfig(roles=["Software Engineer"]))
    assert result.eligible and result.score == 1
    assert "matching terms: Python, SQL" in result.reasons
    assert not contains("JavaScript", "Java")
    assert contains("Zürich", "Zuerich")


@pytest.mark.parametrize("changes,prefs,reason", [
    ({"location": "Berlin"}, {}, "outside configured regions"),
    ({"title": "Sales Associate"}, {}, "title does not match configured roles"),
    ({"expires_at": utcnow() - timedelta(days=1)}, {}, "offer has expired"),
    ({"published_at": utcnow() - timedelta(days=45)}, {}, "offer is older than the configured limit"),
    ({}, {"exclude_companies": ["Example Employer"]}, "excluded company"),
    ({}, {"exclude_keywords": ["Python"]}, "excluded keyword"),
])
def test_matching_rejections(profile, job, changes, prefs, reason):
    result = match_job(job.model_copy(update=changes), profile,
                       SearchConfig(roles=["Software Engineer"], **prefs))
    assert not result.eligible and reason in result.reasons


def test_remote_is_opt_in(profile, job):
    remote = job.model_copy(update={"remote": True, "location": "Remote"})
    assert not match_job(remote, profile, SearchConfig(roles=["Software Engineer"])).eligible
    assert match_job(remote, profile, SearchConfig(roles=["Software Engineer"], include_remote=True)).eligible


def test_jsonld_graph_parsing():
    document = '''<script type="application/ld+json">{"@graph":[{"@type":"JobPosting",
    "title":"Engineer", "hiringOrganization":{"name":"ACME"},
    "jobLocation":{"address":{"addressLocality":"Zürich","addressCountry":"CH"}},
    "description":"<p>Use Python &amp; SQL</p>", "url":"/jobs/one", "datePosted":"2026-11-28"}]}</script>'''
    jobs = jsonld_jobs(document, "https://careers.example.com", SourceConfig(name="test", kind="jsonld"))
    assert len(jobs) == 1
    assert jobs[0].location == "Zürich, CH"
    assert jobs[0].description == "Use Python & SQL"
    assert jobs[0].url == "https://careers.example.com/jobs/one"


def test_rss_and_atom_and_xml_rejection():
    source = SourceConfig(name="rss", kind="rss", url="https://example.com/feed", location="Zurich")
    rss = '<rss><channel><item><title>Engineer</title><link>https://example.com/a</link></item></channel></rss>'
    assert rss_jobs(rss, source)[0].location == "Zurich"
    atom = '''<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>Engineer</title>
    <link href="https://example.com/a"/><summary>Job</summary></entry></feed>'''
    assert rss_jobs(atom, source)[0].description == "Job"
    with pytest.raises(ValueError, match="doctype"):
        rss_jobs('<!DOCTYPE rss [<!ENTITY x "secret">]><rss/>', source)


@pytest.mark.parametrize("url", ["http://example.com", "https://127.0.0.1", "https://localhost/x",
                                 "https://user:password@example.com", "https://192.168.1.1"])
def test_reject_non_public_source_urls(url):
    with pytest.raises(ValueError):
        public_url(url)


async def test_robots_blocks_without_fetching_job_page():
    calls = []

    async def handler(request):
        calls.append(request.url.path)
        return httpx.Response(200, text="User-agent: *\nDisallow: /jobs")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ValueError, match="disallows"):
            await Fetcher(client).get("https://example.com/jobs")
    assert calls == ["/robots.txt"]


async def test_greenhouse_discovery_does_not_treat_updated_as_published():
    async def handler(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, json={"jobs": [{"id": 1, "title": "Engineer",
            "absolute_url": "https://example.com/jobs/1", "location": {"name": "Zurich"},
            "content": "<p>Python</p>", "updated_at": "2000-01-01"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        jobs = await fetch_source(SourceConfig(name="gh", kind="greenhouse", board="example"), Fetcher(client))
    assert len(jobs) == 1 and jobs[0].published_at is None

