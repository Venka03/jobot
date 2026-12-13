import asyncio
from unittest.mock import AsyncMock

import pytest

from jobbot.applications import RequiredAnswer, fill_answer
from jobbot.browser_forms import form_experience
from jobbot.config import AIConfig
from jobbot.engine import Engine
from jobbot.experience import saved_experience
from jobbot.models import DocumentManifest, InputRequest
from jobbot.tailoring import EvidenceMatch, EvidenceReview, Planner, local_plan
from jobbot.telegram import Bot

PROMPT = "What familiarity do you have with prompt engineering for large language models?"
REPLY = "I iteratively refine prompts in Codex based on test failures."
TESTING = "What experience do you have with automated testing?"
FRAMEWORK = "What experience do you have with LangChain?"
HOURS = "How many hours per week can you work?"


@pytest.fixture
def memory(profile):
    profile.answers["Question: " + PROMPT] = REPLY
    return profile


@pytest.mark.parametrize("question", [
    PROMPT, "How familiar are you with prompt design for LLMs?",
    "Please describe your experience with LLM prompt engineering.",
    "What practical experience do you have with designing prompts for large language models (LLMs)?",
])
def test_same_subject(memory, question):
    assert saved_experience(question, memory) == REPLY


@pytest.mark.parametrize("question", [
    "What experience do you have with prompt engineering in production?",
    "What familiarity do you have with prompt engineering and LangChain?",
    "What experience do you have with prompt engineering for LLMs? What is your salary?",
    "How many years of experience do you have with prompt engineering?",
    "Do you have experience with prompt engineering?", HOURS, FRAMEWORK,
])
def test_extra_requirements_are_not_equivalent(memory, question):
    assert not saved_experience(question, memory)


def test_no_guessing_from_conflicts_short_or_negative_answers(memory):
    key = "Question: How familiar are you with prompt engineering?"
    memory.answers[key] = "I only read about it yesterday."
    assert not saved_experience(PROMPT, memory)
    del memory.answers[key]
    for value in ["Yes", "I have never done that."]:
        memory.answers["Question: " + PROMPT] = value
        assert not saved_experience(PROMPT, memory)


async def test_batch_review_uses_only_valid_evidence_and_respects_budget(memory, job, monkeypatch):
    manifest = DocumentManifest()
    memory.answers["form_123"] = "private form response"
    plan = local_plan(job, memory, manifest)
    plan.missing_information = [PROMPT, TESTING, FRAMEWORK, HOURS]
    review = EvidenceReview(supported=[
        EvidenceMatch(question_index=0, evidence_indices=[0]),
        EvidenceMatch(question_index=1, evidence_indices=[1234]),
        EvidenceMatch(question_index=1, evidence_indices=[]),
        EvidenceMatch(question_index=-1, evidence_indices=[0]),
    ])
    generate = AsyncMock(side_effect=[plan, review])
    monkeypatch.setattr("jobbot.tailoring.generate", generate)
    planner = Planner(AIConfig(enabled=True, max_calls_per_scan=2), None)
    result = await planner.plan(job, memory, manifest)
    assert result.missing_information == [FRAMEWORK, HOURS]
    data = generate.await_args.args[3]
    assert data["questions"] == [TESTING, FRAMEWORK]
    assert REPLY in str(data["evidence"])
    for private in [memory.email, "private form response", "Unverified management claim.", job.url]:
        assert private not in str(data)
    assert await planner.experience_answers([PROMPT, FRAMEWORK], memory) == {PROMPT: REPLY}
    assert planner.calls == generate.await_count == 2


async def test_failed_review_keeps_question(memory, monkeypatch):
    monkeypatch.setattr("jobbot.tailoring.generate", AsyncMock(side_effect=ValueError()))
    planner = Planner(AIConfig(enabled=True), None)
    assert await planner.experience_answers([PROMPT, FRAMEWORK], memory) == {PROMPT: REPLY}


async def test_form_semantic_selection_only_returns_applicant_words(memory, monkeypatch):
    question = "What experience do you have with iterating on model instructions?"
    review = EvidenceReview(supported=[EvidenceMatch(question_index=0, evidence_indices=[2])])
    generate = AsyncMock(return_value=review)
    monkeypatch.setattr("jobbot.tailoring.generate", generate)
    fields = [(None, {"label": q, "type": "textarea", "required": True, "choices": []})
              for q in [question, PROMPT + " * (required)", HOURS, FRAMEWORK]]
    answers = await form_experience(fields, memory, AIConfig(enabled=True))
    assert generate.await_args.args[3]["questions"] == [question, FRAMEWORK]
    assert answers == {question: REPLY}
    assert not await form_experience(fields, memory, None)


async def test_form_reuses_only_related_free_text(workspace, job, memory):
    field = AsyncMock()
    route = workspace.config.routes[0]
    info = {"label": "Describe your familiarity with prompt design", "name": "q",
            "choices": [], "type": "textarea"}
    await fill_answer(field, info, route, job, memory)
    field.fill.assert_awaited_once_with(REPLY)
    for extra in [{"label": FRAMEWORK}, {"label": HOURS}, {"type": "select-one", "choices": ["Yes", "No"]}]:
        with pytest.raises(RequiredAnswer):
            await fill_answer(field, {**info, **extra}, route, job, memory)
    field.fill.assert_awaited_once()


async def test_one_job_answer_stays_scoped(workspace, store, job):
    engine = Engine(workspace, store)
    bot = Bot(AsyncMock(chat_id=123), engine, store)
    jid = store.add(job)
    bot.inbox.save_answer(jid, InputRequest(kind="question", question=PROMPT), "only: " + REPLY)
    assert saved_experience(PROMPT, engine.application_profile(jid)) == REPLY
    assert not saved_experience(PROMPT, engine.application_profile("another"))
    assert not saved_experience(PROMPT, workspace.profile())


async def test_already_focused_question_resumes_once_and_asks_only_new_gap(
        workspace, job, store, monkeypatch, memory):
    workspace.config.ai = AIConfig(enabled=True)
    job_id = store.add(job)
    store.transition(job_id, "needs_input", PROMPT, request=InputRequest(kind="question", question=PROMPT))
    bot = Bot(AsyncMock(chat_id=123), Engine(workspace, store), store)
    await bot.deliver_notifications()
    assert bot.inbox.focus()["phase"] == "choose"
    workspace.path(workspace.config.paths.profile).write_text(memory.model_dump_json(), encoding="utf-8")
    plan = local_plan(job, memory, DocumentManifest())
    plan.missing_information = [PROMPT, HOURS]
    generate = AsyncMock(return_value=plan)
    monkeypatch.setattr("jobbot.tailoring.generate", generate)
    resumed = Bot(bot.telegram, Engine(workspace, store), store)
    await resumed.deliver_notifications()
    await asyncio.gather(*resumed.background)
    await resumed.deliver_notifications()
    assert store.get(job_id)["reason"] == HOURS
    assert HOURS in bot.telegram.send.call_args.args[0]
    assert PROMPT not in bot.telegram.send.call_args.args[0]
    generate.assert_awaited_once()
