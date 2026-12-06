
import pytest

from jobbot.applications import DeliveryUncertain, route_for, send_email
from jobbot.config import Route
from jobbot.engine import Engine
from jobbot.tailoring import local_plan
from jobbot.documents import prepare_packet


@pytest.fixture
def smtp(monkeypatch):
    monkeypatch.setenv("SMTP_HOST", "localhost")
    monkeypatch.setenv("SMTP_FROM", "applicant@example.invalid")
    monkeypatch.setenv("SMTP_SECURITY", "plain")
    monkeypatch.delenv("SMTP_USERNAME", raising=False)
    monkeypatch.delenv("SMTP_PASSWORD", raising=False)


async def test_dry_run_never_calls_submission(workspace, store, job, monkeypatch):
    calls = []

    async def fake_submit(*args):
        calls.append(args)
        return "submitted"

    monkeypatch.setattr("jobbot.engine.submit", fake_submit)
    monkeypatch.setenv("JOBBOT_LIVE", "1")
    engine = Engine(workspace, store)
    job_id = store.add(job)
    await engine.prepare(job_id)
    assert store.get(job_id)["status"] == "dry_run"
    assert "blocked" in await engine.apply(job_id)
    assert not calls


async def test_live_submission_is_not_repeated(workspace, store, job, monkeypatch, smtp):
    calls = []

    async def fake_submit(*args):
        calls.append(args)
        return "SMTP accepted"

    monkeypatch.setattr("jobbot.engine.submit", fake_submit)
    monkeypatch.setenv("JOBBOT_LIVE", "1")
    workspace.config.applications.mode = "auto"
    engine = Engine(workspace, store)
    job_id = store.add(job)
    await engine.prepare(job_id)
    assert store.get(job_id)["status"] == "submitted"
    await engine.apply(job_id)
    await engine.scan()
    assert len(calls) == 1
    message = store.db.execute("SELECT message FROM events ORDER BY id DESC").fetchone()[0]
    assert job.url in message and "cv.pdf" in message and "motivation_letter.pdf" in message


async def test_uncertain_delivery_requires_reconciliation(workspace, store, job, monkeypatch, smtp):
    calls = []

    async def fake_submit(*args):
        calls.append(args)
        raise DeliveryUncertain("Connection lost after submit")

    monkeypatch.setattr("jobbot.engine.submit", fake_submit)
    monkeypatch.setenv("JOBBOT_LIVE", "1")
    workspace.config.applications.mode = "auto"
    engine = Engine(workspace, store)
    job_id = store.add(job)
    await engine.prepare(job_id)
    assert store.get(job_id)["status"] == "delivery_uncertain"
    await engine.scan()
    with pytest.raises(ValueError, match="reconcile"):
        await engine.prepare(job_id)
    assert len(calls) == 1


async def test_placeholder_profile_blocks_packet(workspace, store, job):
    profile = workspace.profile().model_copy(update={"is_placeholder": True})
    workspace.path(workspace.config.paths.profile).write_text(profile.model_dump_json(), encoding="utf-8")
    job_id = store.add(job)
    await Engine(workspace, store).prepare(job_id)
    row = store.get(job_id)
    assert row["status"] == "needs_input" and row["packet"] is None


async def test_profile_changes_require_regeneration(workspace, store, job, monkeypatch, smtp):
    workspace.config.applications.mode = "review"
    monkeypatch.setenv("JOBBOT_LIVE", "1")
    engine = Engine(workspace, store)
    job_id = store.add(job)
    await engine.prepare(job_id)
    profile = workspace.profile().model_copy(update={"full_name": "Changed Applicant"})
    workspace.path(workspace.config.paths.profile).write_text(profile.model_dump_json(), encoding="utf-8")
    assert "Profile changed" in await engine.apply(job_id)
    assert store.get(job_id)["status"] == "needs_input"


async def test_missing_route_is_not_reported_as_applied(workspace, store, job, monkeypatch):
    workspace.config.applications.mode = "review"
    workspace.config.routes = []
    monkeypatch.setenv("JOBBOT_LIVE", "1")
    engine = Engine(workspace, store)
    job_id = store.add(job)
    await engine.prepare(job_id)
    assert "No application route" in await engine.apply(job_id)
    assert store.get(job_id)["status"] == "needs_input"


async def test_changed_manifest_requires_new_packet(workspace, store, job, monkeypatch):
    workspace.config.applications.mode = "review"
    monkeypatch.setenv("JOBBOT_LIVE", "1")
    engine = Engine(workspace, store)
    job_id = store.add(job)
    await engine.prepare(job_id)
    workspace.path(workspace.config.paths.documents).write_text(
        '{"documents":[{"kind":"degree_certificate","path":"missing.pdf","enabled":true,"required":true}]}',
        encoding="utf-8",
    )
    assert "document settings changed" in await engine.apply(job_id)
    assert store.get(job_id)["status"] == "needs_input"


async def test_unexpected_adapter_failure_is_not_automatically_replayed(workspace, store, job, monkeypatch, smtp):
    async def fake_submit(*args):
        raise RuntimeError("Unexpected error at unknown submission boundary")

    monkeypatch.setattr("jobbot.engine.submit", fake_submit)
    monkeypatch.setenv("JOBBOT_LIVE", "1")
    workspace.config.applications.mode = "auto"
    engine = Engine(workspace, store)
    job_id = store.add(job)
    await engine.prepare(job_id)
    assert store.get(job_id)["status"] == "delivery_uncertain"



def test_routes_require_exact_host(job):
    evil = job.model_copy(update={"url": "https://careers.example.com.evil.test/a"})
    route = Route(name="email", enabled=True, host="careers.example.com", kind="email", recipient="x@y.test")
    assert route_for(job, [route]) == route
    assert route_for(evil, [route]) is None


def test_smtp_quit_failure_does_not_erase_success(workspace, profile, job, monkeypatch, smtp):
    import smtplib
    messages = []

    class FakeSMTP:
        def __init__(self, *args, **kwargs):
            pass

        def send_message(self, message):
            messages.append(message)
            return {}

        def quit(self):
            raise smtplib.SMTPServerDisconnected("Disconnected after acceptance")

        def close(self):
            pass

    monkeypatch.setattr("jobbot.applications.smtplib.SMTP", FakeSMTP)
    packet = prepare_packet(workspace, job.id, job, profile, workspace.manifest(),
                            local_plan(job, profile, workspace.manifest()))
    receipt = send_email(workspace.config.routes[0], job, profile, packet)
    assert "accepted" in receipt and len(messages) == 1
    assert len(list(messages[0].iter_attachments())) == 2

