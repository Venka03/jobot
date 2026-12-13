import asyncio
import json
from unittest.mock import AsyncMock
from urllib.parse import parse_qs

import httpx
import pytest

from jobbot.config import SourceConfig
from jobbot.engine import Engine
from jobbot.models import Fact, InputRequest
from jobbot.telegram import Bot, Telegram, TelegramError
from jobbot.tailoring import local_plan

CHAT = {"id": 123, "type": "private"}


@pytest.fixture
def bot(workspace, store):
    telegram = AsyncMock(chat_id=123)
    return Bot(telegram, Engine(workspace, store), store)


def waiting(store, job, number, score=0.8):
    job_id = store.add(job.model_copy(update={"url": f"{job.url}/{number}", "company": f"Team {number}"}))
    store.transition(job_id, "needs_input", f"Question {number}?", score=score)
    return job_id


async def say(bot, text="", **fields):
    await bot.handle({"message": {"chat": CHAT, "text": text, **fields}})


def key(bot, label):
    keyboard = bot.telegram.send.call_args.kwargs["keyboard"]
    return next(b["callback_data"] for line in keyboard for b in line if b["text"] == label)


async def tap(bot, data, sender=123):
    await bot.handle({"callback_query": {"id": "test", "from": {"id": sender},
                                         "message": {"chat": CHAT}, "data": data}})


async def test_language_change_clears_outdated_prompt(bot, workspace, store, job):
    first = waiting(store, job.model_copy(update={"description": "German required."}), 1, 0.9)
    second = waiting(store, job, 2)
    await bot.deliver_notifications()
    assert bot.inbox.focus()["id"] == first
    profile = workspace.profile()
    profile.facts.append(Fact(id="lang", text="Spanish B2, German A1", verified=True))
    workspace.path(workspace.config.paths.profile).write_text(profile.model_dump_json(), encoding="utf-8")
    await bot.deliver_notifications()
    assert bot.inbox.focus()["id"] == second
    assert [row["id"] for row in bot.inbox.pending()] == [second]
    await say(bot, "/status")
    assert "Spanish B2, German A1" in bot.telegram.send.call_args.args[0]


async def test_quiet_until_response_and_pick_deferred_after_restart(bot, workspace, store, job):
    first = waiting(store, job, 1)
    second = waiting(store, job, 2, 0.9)
    await bot.deliver_notifications()
    assert bot.inbox.focus()["id"] == second
    later = key(bot, "Do later")
    await tap(bot, later, sender=456)
    store.event("Other source timed out")
    await bot.engine.scan()
    await bot.deliver_notifications()
    assert bot.telegram.send.await_count == 1
    assert store.summary() == {"needs_input": 2}
    resumed = Bot(bot.telegram, Engine(workspace, store), store)
    await resumed.deliver_notifications()
    assert bot.telegram.send.await_count == 1
    await tap(resumed, later)
    await resumed.deliver_notifications()
    assert bot.telegram.send.await_args_list[-2].args[0] == "Other source timed out"
    assert resumed.inbox.focus()["id"] == first
    await tap(resumed, later)
    assert resumed.inbox.focus()["id"] == first
    await say(resumed, "/pending")
    assert "later" in bot.telegram.send.call_args.args[0]
    await tap(resumed, key(resumed, "1. Team 2"))
    assert store.get(first)["deferred"]
    await tap(resumed, key(resumed, "Reject"))
    await resumed.deliver_notifications()
    assert not resumed.inbox.focus() and store.get(second)["status"] == "rejected"
    await say(resumed, f"/pending {first}")
    assert resumed.inbox.focus()["id"] == first


async def test_fact_is_saved_and_rechecked_during_slow_discovery(bot, workspace, store, job, monkeypatch):
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_feed(source, fetcher):
        started.set()
        await release.wait()
        return []

    workspace.config.sources = [SourceConfig(name="slow", kind="arbeitnow", enabled=True)]
    monkeypatch.setattr("jobbot.engine.fetch_source", slow_feed)
    job_id = waiting(store, job, 1)
    await bot.deliver_notifications()
    await tap(bot, key(bot, "Provide data"))
    scan = asyncio.create_task(bot.engine.scan())
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        await asyncio.wait_for(say(bot, "fact: Used a coding assistant."), timeout=2)
        assert "Saved" in bot.telegram.send.call_args.args[0]
        assert workspace.profile().facts[-1].text == "Used a coding assistant."
        await asyncio.wait_for(asyncio.gather(*bot.background), timeout=3)
        assert store.get(job_id)["status"] == "dry_run"
        assert not scan.done()
        await say(bot, "/scan")
        assert "already running" in bot.telegram.send.call_args.args[0]
    finally:
        release.set()
        await scan


async def test_acknowledges_answer_while_application_holds_lock(bot, workspace, store, job):
    waiting(store, job, 1)
    await bot.deliver_notifications()
    await tap(bot, key(bot, "Provide data"))
    async with bot.engine.lock:
        task = asyncio.create_task(say(bot, "fact: Used a coding assistant."))
        await asyncio.sleep(0)
        assert "received your reply" in bot.telegram.send.call_args.args[0]
        assert not task.done()
    await task
    await asyncio.gather(*bot.background)
    assert workspace.profile().facts[-1].text == "Used a coding assistant."


async def test_answer_then_followup_retries_selected_job_and_submits_once(bot, workspace, store, job, monkeypatch):
    monkeypatch.setenv("JOBBOT_LIVE", "1")
    monkeypatch.setenv("SMTP_HOST", "localhost")
    monkeypatch.setenv("SMTP_FROM", "bot@example.invalid")
    workspace.config.applications.mode = "auto"
    submit = AsyncMock(return_value="Received")
    monkeypatch.setattr("jobbot.engine.submit", submit)
    first = waiting(store, job, 1)
    second = waiting(store, job, 2)

    async def plan(self, job, profile, manifest):
        result = local_plan(job, profile, manifest)
        if not any(f.text == "Used Codex for Python development." and f.verified for f in profile.facts):
            result.missing_information = ["What coding tools have you used?"]
        return result

    monkeypatch.setattr("jobbot.tailoring.Planner.plan", plan)
    await say(bot, f"/pending {second}")
    await tap(bot, key(bot, "Provide data"))
    await say(bot, "I can start in May.")
    await asyncio.gather(*bot.background)
    assert workspace.profile().answers["Question: Question 2?"] == "I can start in May."
    await bot.deliver_notifications()
    assert "coding tools" in bot.telegram.send.call_args.args[0]
    assert bot.inbox.focus()["id"] == second
    await tap(bot, key(bot, "Provide data"))
    resumed = Bot(bot.telegram, Engine(workspace, store), store)
    await say(resumed, "fact: Used Codex for Python development.")
    await asyncio.gather(*resumed.background)
    await resumed.deliver_notifications()
    assert resumed.inbox.focus()["id"] == first
    assert store.get(second)["status"] == "submitted"
    submit.assert_awaited_once()
    assert resumed.telegram.document.await_count == 2
    assert submit.await_args.args[1].company == "Team 2"
    assert "Used Codex" in submit.await_args.args[-1].letter_text
    await resumed.deliver_notifications()
    assert resumed.telegram.document.await_count == 2


async def test_choice_restricted_to_job_and_review_gate(bot, store, job, workspace, monkeypatch):
    workspace.config.applications.mode = "review"
    submit = AsyncMock()
    monkeypatch.setattr("jobbot.engine.submit", submit)
    job_id = store.add(job)
    req = InputRequest(kind="field", question="Applied in the last six months?",
                       reference="answers.history", choices=["Yes", "No"])
    store.transition(job_id, "needs_input", req.question, request=req)
    await bot.deliver_notifications()
    await tap(bot, key(bot, "Provide data"))
    await say(bot, "Maybe")
    assert bot.inbox.focus()["phase"] == "answer"
    await say(bot, "only: No")
    await asyncio.gather(*bot.background)
    assert bot.engine.application_profile(job_id).answers["history"] == "No"
    assert "history" not in workspace.profile().answers
    assert store.get(job_id)["status"] == "prepared"
    submit.assert_not_awaited()


async def test_deferred_job_remains_held_on_refresh_and_failed_prompt_retries(bot, store, job):
    job_id = store.add(job)
    store.transition(job_id, "needs_input", "Missing experience")
    bot.telegram.send.side_effect = TelegramError("offline")
    with pytest.raises(TelegramError):
        await bot.deliver_notifications()
    assert not bot.inbox.focus()
    bot.telegram.send.side_effect = None
    await bot.deliver_notifications()
    await tap(bot, key(bot, "Do later"))
    store.add(job.model_copy(update={"description": "Revised description"}))
    await bot.engine.scan()
    await bot.deliver_notifications()
    assert store.get(job_id)["deferred"] and not bot.inbox.focus()


async def test_document_reply_without_caption(bot, store, workspace, job):
    job_id = store.add(job.model_copy(update={"description": "Please upload an academic transcript."}))
    await bot.engine.prepare(job_id)
    await bot.deliver_notifications()
    await tap(bot, key(bot, "Provide data"))
    bot.telegram.download.return_value = b"%PDF-1.4 test transcript"
    await say(bot, document={"file_name": "grades.pdf"})
    await asyncio.gather(*bot.background)
    assert workspace.manifest().documents[0].kind == "transcript"
    assert store.get(job_id)["status"] == "dry_run"


async def test_reuse_saved_file_for_transcript(bot, store, workspace, job):
    (workspace.root / "degree.pdf").write_bytes(b"%PDF-1.4 grades")
    workspace.path(workspace.config.paths.documents).write_text(
        '{"documents":[{"kind":"degree_certificate","path":"degree.pdf","enabled":true}]}',
        encoding="utf-8",
    )
    job_id = store.add(job.model_copy(update={"description": "Please attach your transcript of records."}))
    await bot.engine.prepare(job_id)
    await bot.deliver_notifications()
    await tap(bot, key(bot, "Provide data"))
    await tap(bot, key(bot, "Use a saved file"))
    await tap(bot, key(bot, "degree.pdf"))
    await asyncio.gather(*bot.background)
    assert store.get(job_id)["status"] == "dry_run"
    transcript = next(doc for doc in workspace.manifest().documents if doc.kind == "transcript")
    assert workspace.path(transcript.path).read_bytes() == b"%PDF-1.4 grades"
    bot.telegram.download.assert_not_awaited()


async def test_telegram_inline_keyboard_on_final_chunk():
    messages = []

    async def send(request):
        messages.append(parse_qs(request.content.decode()))
        return httpx.Response(200, json={"ok": True})

    keyboard = [[{"text": "Do later", "callback_data": "later:123"}]]
    async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
        await Telegram("test", 123, client).send("x" * 4100, keyboard=keyboard)
    assert "reply_markup" not in messages[0]
    assert json.loads(messages[1]["reply_markup"][0])["inline_keyboard"] == keyboard


async def test_reply_words_use_telegram_code_entities(workspace, store, job):
    from jobbot.onboarding import PROMPTS

    messages = []

    async def send(request):
        messages.append(parse_qs(request.content.decode()))
        return httpx.Response(200, json={"ok": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
        telegram = Telegram("test", 123, client)
        bot = Bot(telegram, Engine(workspace, store), store)
        job_id = waiting(store, job.model_copy(update={"title": "Software Engineer 🚀 <C++> & AI"}), 1)
        await bot.inbox.show(store.get(job_id), answering=True)
        await telegram.send(PROMPTS["pdf"])
        await telegram.send(PROMPTS["ai"])

    assert "🚀 <C++> & AI" in messages[0]["text"][0]
    assert "reply_markup" in messages[0]
    for message, expected in zip(messages, [["fact:", "only:"], ["original", "tailor"],
                                           ["chatgpt", "api", "offline"]], strict=True):
        data = message["text"][0].encode("utf-16-le")
        words = []
        for entity in json.loads(message["entities"][0]):
            assert entity["type"] == "code"
            start = entity["offset"] * 2
            words.append(data[start:start + 2 * entity["length"]].decode("utf-16-le"))
        assert words == expected


async def test_long_form_choices_keep_absolute_indices(bot, store, job, workspace):
    workspace.config.applications.mode = "review"
    jid = store.add(job)
    req = InputRequest(kind="field", question="Country?", reference="answers.form_country",
                       choices=[f"Country {i}" for i in range(250)])
    store.transition(jid, "needs_input", req.question, request=req)
    await bot.deliver_notifications()
    await tap(bot, key(bot, "Provide data"))
    await tap(bot, key(bot, "Next"))
    assert "9–16 of 250" in bot.telegram.send.call_args.args[0]
    await tap(bot, key(bot, "Country 10"))
    await asyncio.gather(*bot.background)
    assert workspace.profile().answers["form_country"] == "Country 10"


@pytest.mark.parametrize("once", [False, True])
async def test_shared_field_immediately_rechecks_only_equivalent_active_prompts(bot, workspace, store, job, once):
    workspace.config.applications.mode = "review"
    ids = []
    for i in range(5):
        jid = store.add(job.model_copy(update={"url": job.url + str(i)}))
        ids.append(jid)
        request = InputRequest(kind="field", question="Available from?", reference="answers.form_date")
        if i == 3:
            request.reference = "answers.form_different"
        store.transition(jid, "needs_input", request.question, request=request)
    store.defer(ids[2], True)
    store.set_setting(f"answers:{ids[4]}", json.dumps({"form_date": "2027-06-01"}))
    await bot.inbox.show(store.get(ids[0]), answering=True)
    await say(bot, ("only: " if once else "") + "2027-04-01")
    await asyncio.gather(*bot.background)
    assert store.get(ids[0])["status"] == "prepared"
    assert store.get(ids[1])["status"] == ("needs_input" if once else "prepared")
    assert all(store.get(jid)["status"] == "needs_input" for jid in ids[2:])
