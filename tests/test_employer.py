from unittest.mock import AsyncMock

import httpx
import pytest

from jobbot.browser_forms import Classification, Classifications, interpret_fields
from jobbot.config import AIConfig
from jobbot.employer import discover_employer, employer_url, hosted_url
from jobbot.engine import Engine
from jobbot.telegram import Bot

TARGET = "https://example-employer.jobs.personio.com/job/123/apply?language=en"


async def test_public_board_matches_employer_title_and_location(job):
    job = job.model_copy(update={"url": "https://www.linkedin.com/jobs/view/42/"})
    html = """<title>Jobs at Example Employer</title>
        <a href="/job/123"><h3>Software Engineer</h3>Zürich</a>
        <a href="/job/234"><h3>Software Engineer</h3>Munich</a>
        <a href="/job/345"><h3>Senior Software Engineer</h3>Zürich</a>"""

    def handle(request):
        assert request.method == "GET"
        if request.url.host == "example-employer.jobs.personio.com":
            return httpx.Response(200, text=html)
        return httpx.Response(403)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        assert await discover_employer(job, client) == TARGET
        assert not await discover_employer(job.model_copy(update={"location": "Paris"}), client)
        assert not await discover_employer(job.model_copy(update={"title": "Engineer"}), client)


async def test_linkedin_external_apply_link(job):
    job = job.model_copy(update={"url": "https://www.linkedin.com/jobs/view/42/"})
    html = '<a href="/jobs/view/externalApply?url=https%3A%2F%2Fjobs.lever.co%2Facme%2Fabc-123">Apply</a>'
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200, text=html))) as client:
        assert await discover_employer(job, client) == "https://jobs.lever.co/acme/abc-123/apply"


def test_application_url_validation_and_deduplication(store, job):
    assert not hosted_url("https://acme.jobs.personio.com.example.org/job/123")
    assert not hosted_url("https://acme.jobs.personio.com/login")
    for url in ["http://example.org", "https://127.0.0.1/apply", "https://www.linkedin.com/jobs/view/42/",
                "https://name:password@example.org", "https://example.org:8080/upload"]:
        with pytest.raises(ValueError):
            employer_url(url)
    store.bind_form(store.add(job), TARGET)
    other = store.add(job.model_copy(update={"url": job.url + "b"}))
    with pytest.raises(ValueError, match="already belongs"):
        store.bind_form(other, TARGET)


async def test_form_link_from_owner_is_scoped_to_one_job(workspace, job, store):
    workspace.config.applications.adaptive_forms = True
    bot = Bot(AsyncMock(chat_id=123), Engine(workspace, store), store)
    job_id = store.add(job)
    await bot.engine.prepare(job_id)
    store.transition(job_id, "needs_input", "No application route configured for this employer.")
    await bot.deliver_notifications()
    token = bot.inbox.focus()["token"]
    await bot.inbox.callback(f"link:{token}")
    with pytest.raises(ValueError):
        await bot.inbox.reply({"text": "https://localhost/form"})
    await bot.inbox.reply({"text": TARGET})
    assert store.setting(f"employer_url:{job_id}") == TARGET
    assert TARGET not in workspace.profile().answers.values()
    assert bot.inbox.focus()["phase"] == "retry"


async def test_ai_can_only_classify_unknown_labels_and_uses_cache(tmp_path, monkeypatch):
    fields = [(None, {"name": "fname", "type": "text", "label": "Prénom", "value": "private", "required": True})]
    generate = AsyncMock(return_value=Classifications(fields=[
        Classification(index=0, meaning="first_name"), Classification(index=5, meaning="email")]))
    monkeypatch.setattr("jobbot.browser_forms.generate", generate)
    for _ in range(2):
        assert await interpret_fields(fields, AIConfig(enabled=True), tmp_path) == {0: "first_name"}
    generate.assert_awaited_once()
    assert "private" not in str(generate.await_args.args[3])
