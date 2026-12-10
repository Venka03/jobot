import asyncio
import gzip
import json
from unittest.mock import AsyncMock

import httpx
import pytest

from jobbot.ai import codex_json
from jobbot.applications import route_for
from jobbot.config import SearchConfig, Workspace
from jobbot.engine import Engine
from jobbot.matching import match_job
from jobbot.models import Job, Packet
from jobbot.sources import Fetcher
from jobbot.telegram import Bot, TelegramError


@pytest.fixture
def owner(workspace, store):
    telegram = AsyncMock()
    telegram.chat_id = 123
    return Bot(telegram, Engine(workspace, store), store)


async def say(bot, text="", **fields):
    await bot.handle({"message": {"chat": {"id": 123, "type": "private"}, "text": text, **fields}})


async def test_profile_setup_resumes_and_activates(workspace, store, owner):
    await say(owner, "/setup")
    owner.telegram.download.return_value = b"I study mathematics and build Python tools for statistics."
    await say(owner, document={"file_name": "cv.tex", "file_id": "1"})
    await say(owner, "/done")
    resumed = Bot(owner.telegram, Engine(Workspace(workspace.config_path), store), store)
    await say(resumed, "/start")
    assert "LinkedIn" in resumed.telegram.send.call_args.args[0]
    await say(resumed, "https://www.linkedin.com/in/test-applicant/")
    resumed.telegram.download.return_value = b"Name\r\nFinance\r\n"
    await say(resumed, document={"file_name": "Skills.csv", "file_id": "2"})
    await say(resumed, "/done")
    await say(resumed, "offline")
    assert "I study mathematics" in resumed.telegram.send.call_args.args[0]
    await say(resumed, "all")
    await say(resumed, "Test | Applicant | person@example.invalid | Zurich")
    choices = resumed.telegram.send.call_args.args[0]
    assert all(role in choices for role in ["Quantitative Analyst", "Risk Analyst", "Software Engineer", "Credit Analyst"])
    await say(resumed, "2, Software Engineer, !Risk Analyst")
    await say(resumed, "internship, working student")
    await say(resumed, "hybrid Munich, local Garching\nremote Worldwide")
    await say(resumed, "greenhouse example")
    await say(resumed, "review")
    fresh = Workspace(workspace.config_path)
    assert not store.setting("setup_draft")
    assert fresh.config.applications.mode == "review"
    assert fresh.profile().links == ["https://www.linkedin.com/in/test-applicant/"]
    assert fresh.profile().answers["last_name"] == "Applicant"
    assert fresh.config.search.roles == ["Quantitative Analyst", "Software Engineer"]
    assert fresh.config.search.excluded_roles == ["Risk Analyst"]
    assert {"arbeitnow", "himalayas", "jsonld", "greenhouse"} <= {s.kind for s in fresh.config.sources}
    assert fresh.config.search.employment_types == ["internship", "working student"]
    assert [(p.mode, p.region) for p in fresh.config.search.work_preferences] == [
        ("hybrid", "Munich"), ("local", "Garching"), ("remote", "Worldwide")]
    assert (fresh.path(fresh.config.paths.cv_template).parent.parent / "original.tex").exists()


async def test_missing_document_retry_receipt_and_feedback(workspace, store, owner, job, monkeypatch):
    workspace.config.applications.mode = "auto"
    monkeypatch.setenv("JOBBOT_LIVE", "1")
    monkeypatch.setenv("SMTP_HOST", "localhost")
    monkeypatch.setenv("SMTP_FROM", "applicant@example.invalid")
    send = AsyncMock(return_value="employer receipt")
    monkeypatch.setattr("jobbot.engine.submit", send)
    job = job.model_copy(update={"description": "Please include your degree certificate."})
    job_id = store.add(job)
    await owner.engine.prepare(job_id)
    row = store.get(job_id)
    assert row["status"] == "needs_input" and f"/attach {job_id} degree_certificate" in row["reason"]
    send.assert_not_awaited()
    owner.telegram.download.return_value = b"%PDF-1.4 test certificate"
    await say(owner, caption=f"/attach {job_id} degree", document={"file_name": "wrong.pdf"})
    owner.telegram.download.assert_not_awaited()
    await say(owner, caption=f"/attach {job_id} degree_certificate", document={"file_name": "degree.pdf"})
    await asyncio.gather(*owner.background)
    row = store.get(job_id)
    assert row["status"] == "submitted"
    send.assert_awaited_once()
    packet = Packet.model_validate_json(row["packet"])
    assert packet == send.await_args.args[-1]
    paths = []
    async def intermittent(path, caption):
        if len(paths) == 1:
            raise TelegramError("offline")
        paths.append(path)
    owner.telegram.document.side_effect = intermittent
    with pytest.raises(TelegramError):
        await owner.deliver_notifications()
    owner.telegram.document.side_effect = None
    await owner.deliver_notifications()
    await owner.deliver_notifications()
    delivered = owner.telegram.document.await_args_list
    assert [c.args[0].name for c in delivered] == ["cv.pdf", "motivation_letter.pdf",
                                                   "motivation_letter.pdf", "degree_certificate.pdf"]
    assert delivered[-1].args[0].read_bytes() == b"%PDF-1.4 test certificate"
    await say(owner, f"/feedback {job_id} Lead with the university project.")
    assert "Lead with the university project." in store.writing_feedback()[0]


def test_ranked_arrangements_and_employment(profile, job):
    prefs = SearchConfig(roles=["Software Engineer", "Analyst"], prioritize_roles=True,
                         work_preferences=[{"mode": "hybrid", "region": "Munich"},
                                           {"mode": "remote", "region": "Worldwide"}],
                         employment_types=["internship"])
    def match(title, location, workplace):
        return match_job(job.model_copy(update={"title": title, "location": location, "workplace": workplace,
                                               "employment": "Full-time Internship"}), profile, prefs)
    assert match("Software Engineer", "München", "hybrid").score > match("Analyst", "Worldwide", "remote").score
    assert not match("Software Engineer", "Munich", "onsite").eligible
    assert not match("Software Engineer", "Germany", "remote").eligible
    assert not match("Software Engineer", "Worldwide", "hybrid").eligible
    prefs.employment_types = ["full time"]
    assert not match("Software Engineer", "Munich", "hybrid").eligible


def test_codex_uses_local_auth_without_exporting_secrets(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "example")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "example")
    monkeypatch.setattr("jobbot.ai.shutil.which", lambda name: "/local/codex.exe")
    def run(args, *, cwd, env, input, **kwargs):
        assert "forced_login_method=\"chatgpt\"" in args and "read-only" in args
        assert "OPENAI_API_KEY" not in env and "TELEGRAM_BOT_TOKEN" not in env
        assert json.loads((cwd / "schema.json").read_text()) == {"type": "object"}
        assert b"candidate" in input
        (cwd / "result.json").write_text('{"ok":true}')
        return type("Exit", (), {"returncode": 0})()
    monkeypatch.setattr("jobbot.ai.subprocess.run", run)
    assert json.loads(codex_json("Use supplied data", "candidate", {"type": "object"}, 30)) == {"ok": True}


async def test_compressed_feed_and_greenhouse_route(job):
    async def transport(request):
        return httpx.Response(200, headers={"content-encoding": "gzip"}, content=gzip.compress(b"hello"))
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        assert (await Fetcher(client)._get("https://example.com")).text == "hello"
    url = "https://job-boards.greenhouse.io/acme/jobs/12345"
    direct = Job(**{**job.model_dump(), "apply_url": url})
    assert route_for(direct, [], True).host == "job-boards.greenhouse.io"
    assert route_for(direct, []) is None
    assert route_for(direct.model_copy(update={"apply_url": url.replace("greenhouse.io", "example.com")}), [], True) is None


def test_changed_listing_invalidates_only_unsent_packet(store, job):
    job_id = store.add(job)
    store.transition(job_id, "prepared")
    revised = job.model_copy(update={"description": "Now requires a transcript"})
    assert store.add(revised) == job_id
    assert store.get(job_id)["status"] == "new"
    assert Job.model_validate_json(store.get(job_id)["payload"]) == revised
    store.transition(job_id, "submitted")
    store.add(job)
    assert store.get(job_id)["status"] == "submitted"


async def test_scan_prioritizes_preferred_offer_before_quota(workspace, store, job, monkeypatch):
    workspace.config.applications.mode = "auto"
    workspace.config.bot.max_applications_per_day = 1
    workspace.config.search.roles = ["Research Assistant", "Software Engineer"]
    workspace.config.search.prioritize_roles = True
    lower = store.add(job)
    preferred = store.add(job.model_copy(update={"title": "Research Assistant", "url": job.url + "b"}))
    monkeypatch.setenv("JOBBOT_LIVE", "1")
    monkeypatch.setenv("SMTP_HOST", "localhost")
    monkeypatch.setenv("SMTP_FROM", "example@example.invalid")
    monkeypatch.setattr("jobbot.engine.submit", AsyncMock(return_value="test accepted"))
    await Engine(workspace, store).scan()
    assert store.get(preferred)["status"] == "submitted"
    assert store.get(lower)["status"] == "prepared"


async def test_profile_step_replay_after_telegram_timeout(owner):
    await say(owner, "/setup")
    owner.telegram.download.return_value = b"I study mathematics and build Python tools for statistics."
    await say(owner, document={"file_name": "cv.tex", "file_id": "1"})
    await say(owner, "/done")
    update = {"update_id": 103, "message": {"chat": {"id": 123, "type": "private"}, "text": "/done"}}
    owner.telegram.send.side_effect = TelegramError("timeout")
    with pytest.raises(TelegramError):
        await owner.handle(update)
    owner.telegram.send.side_effect = None
    await owner.handle(update)
    assert owner.setup.draft()["stage"] == "ai"
    assert "Choose chatgpt" in owner.telegram.send.call_args.args[0]


def test_approved_pdf_used_only_for_unchanged_fact_selection(workspace, profile, job):
    from jobbot.documents import prepare_packet
    from jobbot.tailoring import local_plan

    original = workspace.root / "original.pdf"
    original.write_bytes(b"%PDF-1.4 approved original")
    workspace.config.paths.original_cv_pdf = "original.pdf"
    plan = local_plan(job, profile, workspace.manifest())
    packet = prepare_packet(workspace, job.id, job, profile, workspace.manifest(), plan)
    assert workspace.path(packet.attachments[0].path).read_bytes() == original.read_bytes()
    plan.fact_ids = plan.fact_ids[:1]
    packet = prepare_packet(workspace, job.id, job, profile, workspace.manifest(), plan)
    assert workspace.path(packet.attachments[0].path).read_bytes() != original.read_bytes()
