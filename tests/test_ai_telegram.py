import json

import httpx
import pytest

from jobbot.config import AIConfig
from jobbot.engine import Engine
from jobbot.models import DocumentManifest
from jobbot.tailoring import Planner, requested_documents
from jobbot.telegram import Bot, Telegram, TelegramError


async def test_ai_rejects_unknown_fact_and_does_not_receive_contact_data(profile, job, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    seen = []

    async def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"status": "completed", "output": [{"type": "message", "content": [
            {"type": "output_text", "text": json.dumps({"fact_ids": ["made_up"], "motivation": "Interested.",
                "required_document_kinds": [], "missing_information": []})}]}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ValueError, match="unverified"):
            await Planner(AIConfig(enabled=True), client).plan(job, profile, DocumentManifest())
    payload = json.dumps(seen)
    assert profile.email not in payload and profile.phone not in payload and "test-key" not in payload
    assert not seen[0]["store"] and seen[0]["text"]["format"]["strict"]


def test_document_requests_are_detected(job):
    job = job.model_copy(update={"description": "Please upload your degree certificate and academic transcript."})
    assert requested_documents(job, DocumentManifest()) == ["degree_certificate", "transcript"]


async def test_unauthorized_telegram_chat_gets_no_access(workspace, store):
    calls = []

    async def handler(request):
        calls.append(request)
        return httpx.Response(200, json={"ok": True, "result": {}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        bot = Bot(Telegram("fake-token", 123, client), Engine(workspace, store), store)
        for chat in [{"id": 456, "type": "private"}, {"id": 123, "type": "group"}]:
            await bot.handle({"message": {"chat": chat, "text": "/status"}})
        assert not calls
        await bot.handle({"message": {"chat": {"id": 123, "type": "private"}, "text": "/status"}})
        assert len(calls) == 1


async def test_telegram_errors_do_not_leak_bot_token():
    async def handler(request):
        return httpx.Response(401, json={"ok": False})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        telegram = Telegram("secret-bot-token", 123, client)
        with pytest.raises(TelegramError) as error:
            await telegram.send("hello")
    assert "secret-bot-token" not in str(error.value)

