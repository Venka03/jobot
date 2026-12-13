import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest

from jobbot.careers import bmw, personio, siemens
from jobbot.config import SearchConfig, SourceConfig
from jobbot.employer import hosted_url
from jobbot.engine import Engine
from jobbot.linkedin import indexed_job
from jobbot.models import Job
from jobbot.telegram import Bot

BMW = "https://jobs.bmwgroup.com/job/M%C3%BCnchen-Praktikant-Software-Engineering/4321/"
SIEMENS = "https://jobs.siemens.com/en_US/externaljobs/JobDetail/123"
ATS = "https://example.jobs.personio.com/job/123"
PREFS = SearchConfig(regions=["Munich"], roles=["Software Engineer"], employment_types=["internship"])


def response(url, text):
    return httpx.Response(200, text=text, request=httpx.Request("GET", url))


async def test_public_bmw_sitemap_and_full_description():
    other = BMW.replace("M%C3%BCnchen", "Paris")
    index = f'<urlset xmlns="urn:map"><url><loc>{other}</loc></url><url><loc>{BMW}</loc></url></urlset>'
    description = "Software tools for development and testing. " * 6
    detail = f"""<div class="joblayouttoken displayDTM">
    <h1><span lang="de" class="rtltextaligneligible">Praktikant Software Engineering</span></h1>
    <span class="rtltextaligneligible">04.12.26</span>
    <span class="rtltextaligneligible">{description}</span></div>"""
    fetcher = AsyncMock()
    fetcher.get.side_effect = [response(BMW, index), response(BMW, detail)]
    jobs = await bmw(SourceConfig(name="BMW", kind="bmw"), fetcher, PREFS, 0)
    assert len(jobs) == 1 and jobs[0].location == "München"
    assert jobs[0].published_at.year == 2026 and jobs[0].description == description.strip()
    assert fetcher.get.await_args.args[0] == BMW


async def test_siemens_public_search():
    results = f"""<article class="article--result"><h3><a href="{SIEMENS}">Intern Software Engineering</a></h3></article>"""
    detail = """<div id="section0__content"><div class="article__content__view__field">
    <div class="article__content__view__field__label">Location(s)</div>
    <div class="article__content__view__field__value">Munich - Germany</div></div></div>
    <div id="section1__content">Software development with C++.</div>"""
    fetcher = AsyncMock()
    fetcher.get.side_effect = [response(SIEMENS, results), response(SIEMENS, detail)]
    jobs = await siemens(SourceConfig(name="Siemens", kind="siemens", max_pages=1), fetcher, PREFS, 0)
    assert len(jobs) == 1 and jobs[0].url == SIEMENS and "Munich" in jobs[0].location
    assert "Intern%20Munich" in fetcher.get.await_args_list[0].args[0]


async def test_personio_xml_uses_board_domain_and_scoped_application():
    xml = """<positions><position><id>123</id><office>Munich</office><name>Software Engineer</name>
    <jobDescriptions><jobDescription><value><![CDATA[<p>Build software.</p>]]></value></jobDescription>
    </jobDescriptions><applyUrl>https://unrelated.example/apply</applyUrl></position></positions>"""
    fetcher = AsyncMock()
    fetcher.get.return_value = response(ATS, xml)
    jobs = await personio(SourceConfig(kind="personio", name="Example", board="example"), fetcher)
    assert jobs[0].apply_url == ATS + "/apply?language=en" and jobs[0].description == "Build software."


def test_linkedin_and_employer_listing_reuse_identity(store, job):
    linkedin = job.model_copy(update={"url": "https://www.linkedin.com/jobs/view/101/", "source": "LinkedIn"})
    employer = job.model_copy(update={"url": ATS, "source": "Personio"})
    jid = store.add(linkedin)
    assert store.add(employer) == jid
    assert Job.model_validate_json(store.get(jid)["payload"]).apply_url == hosted_url(ATS)
    assert store.add(linkedin) == jid
    assert Job.model_validate_json(store.get(jid)["payload"]).apply_url
    store.transition(jid, "rejected")
    assert store.add(employer) == jid and store.get(jid)["status"] == "rejected"
    assert store.add(employer.model_copy(update={"url": ATS+"4"})) != jid


def test_indexed_board_allowlist(job):
    row = {"source_url": ATS, "description": job.description, "company": job.company, "job_title": job.title}
    assert not indexed_job(row, "LinkedIn")
    assert indexed_job(row, "LinkedIn", employer_boards=True).url == ATS
    assert not indexed_job(dict(row, source_url="https://random.example/job/123"), "LinkedIn", employer_boards=True)
    assert hosted_url("https://jobs.ashbyhq.com/team/87654321-0123-4567-89ab-0123456789ab").endswith("/application")
    assert not hosted_url("https://jobs.ashbyhq.com.example.org/team/87654321-0123-4567-89ab-0123456789ab")


async def test_unsupported_portal_never_spends_ai_or_blocks_queue(workspace, job, store, monkeypatch):
    workspace.config.applications.mode = "auto"
    workspace.config.applications.adaptive_forms = True
    workspace.config.ai.enabled = True
    planner = AsyncMock()
    monkeypatch.setattr("jobbot.tailoring.generate", planner)
    bot = Bot(AsyncMock(chat_id=123), Engine(workspace, store), store)
    jid = store.add(job.model_copy(update={"url": SIEMENS}))
    await bot.engine.prepare(jid)
    assert store.get(jid)["status"] == "manual" and not bot.inbox.pending()
    planner.assert_not_called()
    workspace.config.ai.enabled = False
    await bot.engine.manual_documents(jid)
    assert store.get(jid)["packet"] and store.get(jid)["status"] == "manual"
    await bot.handle({"message": {"chat": {"id": 123, "type": "private"}, "text": f"/applied {jid}"}})
    assert store.get(jid)["status"] == "applied_manually"
    with pytest.raises(ValueError):
        await bot.engine.prepare(jid)


async def test_easy_apply_handoff_retries_only_with_owner_form(workspace, job, store, monkeypatch):
    workspace.config.applications.mode = "review"
    workspace.config.applications.adaptive_forms = True
    jid = store.add(job.model_copy(update={"url": "https://www.linkedin.com/jobs/view/13/", "easy_apply": True}))
    bot = Bot(AsyncMock(chat_id=123), Engine(workspace, store), store)
    await bot.engine.prepare(jid)
    assert store.get(jid)["status"] == "manual"
    await bot.handle({"message": {"chat": {"id": 123, "type": "private"}, "text": f"/form {jid} {ATS}"}})
    await asyncio.gather(*bot.background)
    assert store.get(jid)["status"] == "prepared"
    assert store.setting(f"resolved_url:{jid}") == hosted_url(ATS)


def test_provider_redirect_to_public_form(job):
    row = {"source_url": "https://www.linkedin.com/jobs/view/101/",
           "final_url": "https://www.linkedin.com/jobs/view/externalApply?url=https%3A%2F%2Fexample.jobs.personio.com%2Fjob%2F123",
           "description": job.description, "company": job.company, "job_title": job.title}
    assert indexed_job(row, "LinkedIn").apply_url == ATS


@pytest.mark.parametrize("target", [ATS, BMW, SIEMENS])
def test_new_employer_link_does_not_release_manual_job(store, job, target):
    linkedin = job.model_copy(update={"url": "https://www.linkedin.com/jobs/view/101/", "source": "LinkedIn"})
    employer = job.model_copy(update={"url": target, "source": "Employer"})
    jid = store.add(linkedin)
    store.transition(jid, "manual", "Review")
    assert store.add(employer) == jid
    assert store.add(linkedin) == jid
    row = store.get(jid)
    assert row["status"] == "manual"
    assert Job.model_validate_json(row["payload"]).apply_url == (hosted_url(target) or target)


async def test_manual_files_are_scoped_and_flag_missing_attachments(workspace, job, store):
    from jobbot.applications import validate_route
    from jobbot.models import Packet

    workspace.config.applications.required_document_kinds = ["transcript"]
    jid = store.add(job)
    store.transition(jid, "manual", "Review")
    await Engine(workspace, store).manual_documents(jid)
    packet = Packet.model_validate_json(store.get(jid)["packet"])
    assert packet.manual_only and "transcript" in " ".join(packet.warnings)
    with pytest.raises(ValueError, match="Manual documents"):
        validate_route(None, workspace.profile(), job, packet)
