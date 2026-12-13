from datetime import datetime, timezone
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from jobbot.browser_forms import load_posting, title_matches
from jobbot.careers import company_listings
from jobbot.config import SearchConfig, SourceConfig
from jobbot.documents import MissingInformation
from jobbot.engine import Engine
from jobbot.linkedin import indexed_job
from jobbot.matching import match_job
from jobbot.telegram import Bot

BOARD = "https://example.jobs.personio.de/job/111"


def test_title_extension_needs_same_posting(job):
    job.title = "Working Student Software Engineer"
    job.apply_url = BOARD
    current = BOARD + "/apply?language=en"
    heading = "Working Student Software Engineer - App Growth (m/f/d)"
    assert title_matches(job, current, heading)
    assert title_matches(job, current, job.title + " (all genders)")
    assert not title_matches(job, current.replace("/111/", "/112/"), job.title)
    assert not title_matches(job, current.replace("example.", "other."), heading)
    assert not title_matches(job, current, "Working Student Software Engineering Manager")
    assert not title_matches(job, current, job.title + " - Senior")
    job.apply_url = ""
    assert not title_matches(job, job.url, heading)


async def test_navigation_only_retries_transient_failures(monkeypatch):
    pytest.importorskip("playwright.async_api")
    pause = AsyncMock()
    monkeypatch.setattr("jobbot.browser_forms.asyncio.sleep", pause)
    page = AsyncMock(url=BOARD)
    page.goto.side_effect = [Mock(status=s) for s in (503, 502, 200)]
    await load_posting(page, BOARD, "example.jobs.personio.de", "load")
    assert page.goto.await_count == 3 and pause.await_count == 2
    page.goto.side_effect = [Mock(status=403)]
    with pytest.raises(MissingInformation, match="403"):
        await load_posting(page, BOARD, "example.jobs.personio.de", "load")
    assert page.goto.await_count == 4


@pytest.mark.parametrize("title,description,ok", [
    ("Digital Transformation Intern", "Build Python scripts and maintain software.", True),
    ("Engineering Automation Intern", "Develop internal software using SQL.", True),
    ("Digital Transformation Intern", "Build software with Kotlin.", False),
    ("Digital Transformation Intern", "Use Python to prepare slides.", False),
    ("Sales Automation Intern", "Build software with Python.", False),
    ("Digital Transformation Intern", "Build software with Python. German is required.", False),
    ("Digital Transformation Manager", "Build software with Python.", False),
])
def test_responsibilities_need_verified_skills_and_pass_normal_filters(profile, job, title, description, ok):
    from jobbot.models import Fact
    profile.facts.append(Fact(id="lang", text="German A1", verified=True))
    prefs = SearchConfig(roles=["Software Engineer"], match_responsibilities=True, employment_types=["internship"])
    job.title, job.description = title, description
    result = match_job(job, profile, prefs)
    assert result.eligible is ok
    if ok:
        assert any("matching duties" in reason for reason in result.reasons)
        prefs.excluded_roles = ["Software Engineer"]
        assert not match_job(job, profile, prefs).eligible
        prefs.excluded_roles = []
        prefs.match_responsibilities = False
        assert not match_job(job, profile, prefs).eligible


async def test_bulk_screen_keeps_preparation_budget_for_matches(workspace, job, store):
    workspace.config.search.prioritize_roles = True
    workspace.config.bot.max_jobs_per_scan = 1
    for i in range(5):
        store.add(job.model_copy(update={"title": "Design", "url": job.url + str(i)}))
    store.add(job)
    await Engine(workspace, store).scan()
    assert store.summary() == {"filtered": 5, "dry_run": 1}


async def test_daily_report_local_day_and_receipt_counts(workspace, job, store):
    workspace.config.bot.daily_report_hour = 20
    now = datetime(2026, 12, 13, 19, 0, tzinfo=timezone.utc)
    bot = Bot(AsyncMock(chat_id=123), Engine(workspace, store), store)
    for status in ("submitted", "delivery_uncertain", "manual", "needs_input"):
        store.transition(store.add(job.model_copy(update={"url": job.url + status})), status)
    store.db.execute("UPDATE jobs SET created_at=?,updated_at=?", (now.isoformat(), now.isoformat()))
    bot.schedule_report(now.replace(hour=18))
    assert not store.setting("last_report_day")
    bot.schedule_report(now)
    bot.schedule_report(now)
    rows = store.db.execute("SELECT message FROM events WHERE message LIKE 'JobBot ·%'").fetchall()
    assert len(rows) == 1
    assert "Confirmed submissions 1" in rows[0][0] and "Unconfirmed submissions 1" in rows[0][0]
    await bot.handle({"message": {"chat": {"id": 123, "type": "private"}, "text": "/report"}})
    assert "Finish yourself 1" in bot.telegram.send.call_args.args[0]


@pytest.mark.parametrize("kind,url", [
    ("sap", "https://jobs.sap.com/en/jobs/123/working-student-software-engineering/"),
    ("allianz", "https://careers.allianz.com/global/en/job/123/Werkstudent-Software-Engineering"),
    ("mtu", "https://jobs.mtu.de/job/M%C3%BCnchen-Praktikant-Software-Engineering/123/"),
])
async def test_employer_sitemaps(kind, url):
    def sitemap(*links):
        return "<urlset>" + "".join(f"<url><loc>{v}</loc></url>" for v in links) + "</urlset>"

    responses = []
    if kind == "allianz":
        responses.append(httpx.Response(200, text=sitemap("https://careers.allianz.com/global/en/sitemap2.xml")))
    responses.append(httpx.Response(200, text=sitemap(url, url.replace("https://", "https://other.invalid/"))))
    html = '''<script type="application/ld+json">{"@type":"JobPosting","title":"Software Engineer",
        "description":"Develop software","jobLocation":"Munich"}</script>'''
    if kind == "mtu":
        html = '<h1>Praktikant Software Engineering</h1><div itemprop="description">Develop software</div>'
    responses.append(httpx.Response(200, request=httpx.Request("GET", url.replace("/123/", "/77-de_DE/")
                                                              if kind == "mtu" else url), text=html))
    fetcher = AsyncMock()
    fetcher.get.side_effect = responses
    prefs = SearchConfig(regions=["Munich"], roles=["Software Engineer"])
    jobs = await company_listings(SourceConfig(kind=kind, name=kind), fetcher, prefs, 0)
    assert len(jobs) == 1 and jobs[0].url == url and jobs[0].description == "Develop software"


def test_indexed_portals_are_bounded(job):
    row = {"source_url": "https://jobs.smartrecruiters.com/BoschGroup/123-working-student?tracking=removed",
           "job_title": job.title, "description": job.description, "company": "Bosch"}
    result = indexed_job(row, "LinkedIn", employer_boards=True)
    assert result.url == result.apply_url == row["source_url"].split("?")[0]
    for url in ["https://jobs.smartrecruiters.com/other/123-job", "https://jobs.infineon.com/login",
                "https://ag.wd3.myworkdayjobs.com.invalid/Airbus/job/123"]:
        assert not indexed_job(dict(row, source_url=url), "LinkedIn", employer_boards=True)
