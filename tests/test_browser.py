from pathlib import Path

import pytest

from jobbot.applications import submit_browser, validate_route
from jobbot.config import Route
from jobbot.documents import MissingInformation, prepare_packet
from jobbot.tailoring import local_plan

playwright_api = pytest.importorskip("playwright.async_api")


@pytest.fixture
async def browser_mock(monkeypatch):
    async with playwright_api.async_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).is_file():
            pytest.skip("Install Chromium: python -m playwright install chromium")
    state = {"posts": [], "extra": "", "captcha": ""}
    original = playwright_api.Browser.new_context

    async def new_context(browser, *args, **kwargs):
        context = await original(browser, *args, **kwargs)

        async def handle(route):
            request = route.request
            if request.method == "POST":
                state["posts"].append(request.post_data_buffer)
                await route.fulfill(status=200, content_type="text/html",
                                    body='<html><body><div id="success">Your application has been received</div></body></html>')
            else:
                if state.pop("temporary_outage", False):
                    await route.fulfill(status=503, content_type="text/html", body="Unavailable")
                    return
                body = '''<html><body>''' + state["captcha"] + '''
                <form id="application" method="post" action="/submit" enctype="multipart/form-data">
                <input name="name" required><input name="email" type="email" required>
                <input name="cv" type="file" required><input name="letter" type="file" required>
                ''' + state["extra"] + '''<button type="submit">Apply</button></form></body></html>'''
                await route.fulfill(status=200, content_type="text/html", body=state.get("form", body))

        await context.route("**/*", handle)
        return context

    monkeypatch.setattr(playwright_api.Browser, "new_context", new_context)
    return state


def packet_and_route(workspace, job, profile):
    packet = prepare_packet(workspace, job.id, job, profile, workspace.manifest(),
                            local_plan(job, profile, workspace.manifest()))
    route = Route(name="browser-test", enabled=True, host="careers.example.com", kind="browser",
                  form_selector="#application", submit_selector="button", success_selector="#success",
                  fields={"[name='name']": "profile.full_name", "[name='email']": "profile.email"},
                  files={"[name='cv']": "cv", "[name='letter']": "motivation_letter"})
    return packet, route


async def test_real_browser_uploads_documents_and_confirms(workspace, job, profile, browser_mock):
    packet, route = packet_and_route(workspace, job, profile)
    validate_route(route, profile, job, packet)
    receipt = await submit_browser(route, job, profile, packet)
    assert "confirmed" in receipt and len(browser_mock["posts"]) == 1
    assert b'filename="cv.pdf"' in browser_mock["posts"][0]
    assert b'filename="motivation_letter.pdf"' in browser_mock["posts"][0]
    assert profile.email.encode() in browser_mock["posts"][0]
    assert (Path(packet.directory) / "submission_confirmation.png").is_file()


async def test_real_browser_stops_at_unknown_required_question(workspace, job, profile, browser_mock):
    browser_mock["extra"] = '<input name="salary_expectation" required>'
    packet, route = packet_and_route(workspace, job, profile)
    with pytest.raises(MissingInformation, match="salary_expectation"):
        await submit_browser(route, job, profile, packet)
    assert not browser_mock["posts"]


async def test_inbox_answers_required_form_then_submits_once(workspace, job, store, browser_mock, monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock

    from jobbot.engine import Engine
    from jobbot.telegram import Bot

    browser_mock["extra"] = """
        <label>Available from<input type="date" name="start" required></label>
        <label>Student<select name="student" required>
        <option value="">Select</option><option value="y">Yes</option><option value="n">No</option>
        </select></label>"""
    _, route = packet_and_route(workspace, job, workspace.profile())
    workspace.config.routes = [route]
    workspace.config.applications.mode = "auto"
    monkeypatch.setenv("JOBBOT_LIVE", "1")
    bot = Bot(AsyncMock(chat_id=123), Engine(workspace, store), store)
    job_id = store.add(job)
    await bot.engine.prepare(job_id)
    chat = {"id": 123, "type": "private"}

    async def press(label):
        keys = bot.telegram.send.call_args.kwargs["keyboard"]
        data = next(b["callback_data"] for line in keys for b in line if b["text"] == label)
        await bot.handle({"callback_query": {"from": {"id": 123}, "message": {"chat": chat},
                                             "id": "test", "data": data}})

    await bot.deliver_notifications()
    assert "Available from" in bot.telegram.send.call_args.args[0]
    await press("Provide data")
    await bot.handle({"message": {"chat": chat, "text": "2027-03-01"}})
    await asyncio.gather(*bot.background)
    assert not browser_mock["posts"]
    await bot.deliver_notifications()
    await press("Provide data")
    await press("Yes")
    await asyncio.gather(*bot.background)
    assert store.get(job_id)["status"] == "submitted"
    assert len(browser_mock["posts"]) == 1
    assert b"2027-03-01" in browser_mock["posts"][0]
    assert b'name="student"\r\n\r\ny' in browser_mock["posts"][0]


async def test_real_browser_does_not_bypass_captcha(workspace, job, profile, browser_mock):
    browser_mock["captcha"] = '<div class="g-recaptcha">Manual challenge</div>'
    packet, route = packet_and_route(workspace, job, profile)
    with pytest.raises(MissingInformation, match="CAPTCHA"):
        await submit_browser(route, job, profile, packet)
    assert not browser_mock["posts"]



async def test_new_required_upload_on_employer_form(workspace, job, profile, browser_mock, monkeypatch):
    from jobbot.applications import RequiredUpload
    from jobbot.models import Document, DocumentManifest

    packet, route = packet_and_route(workspace, job, profile)
    route.match_document_labels = True
    browser_mock["extra"] = '<label>Degree certificate<input type="file" name="degree" required></label>'
    with pytest.raises(RequiredUpload, match="degree_certificate"):
        await submit_browser(route, job, profile, packet)
    assert not browser_mock["posts"]
    (workspace.root / "degree.pdf").write_bytes(b"%PDF approved degree")
    manifest = DocumentManifest(documents=[Document(kind="degree_certificate", path="degree.pdf", enabled=True)])
    plan = local_plan(job, profile, manifest)
    plan.required_document_kinds = ["degree_certificate"]
    packet = prepare_packet(workspace, job.id, job, profile, manifest, plan)
    validate_route(route, profile, job, packet)
    # Chromium omits file bodies from intercepted request.post_data_buffer.
    # Inspect the actual File object selected in the form before it is sent.
    selected = []
    original = playwright_api.Locator.set_input_files

    async def record_file(locator, path, **kwargs):
        await original(locator, path, **kwargs)
        if Path(path).name == "degree_certificate.pdf":
            selected.append(await locator.evaluate("el => el.files[0].text()"))

    monkeypatch.setattr(playwright_api.Locator, "set_input_files", record_file)
    await submit_browser(route, job, profile, packet)
    assert selected == ["%PDF approved degree"]
    assert len(browser_mock["posts"]) == 1
    assert b'filename="degree_certificate.pdf"' in browser_mock["posts"][0]


async def test_greenhouse_hosted_form_after_onboarding(workspace, job, profile, browser_mock):
    from jobbot.applications import route_for

    job = job.model_copy(update={"url": "https://job-boards.greenhouse.io/example/jobs/123"})
    profile.answers.update(first_name="Test", last_name="Applicant")
    packet, _ = packet_and_route(workspace, job, profile)
    route = route_for(job, [], greenhouse_forms=True)
    browser_mock["form"] = """<form method="post" action="/submit" enctype="multipart/form-data">
        <input id="first_name" name="first_name" required><input id="last_name" name="last_name" required>
        <input id="email" name="email" required><input id="resume" name="resume" type="file" required>
        <input id="cover_letter" name="letter" type="file" required><button type="submit">Apply</button></form>"""
    validate_route(route, profile, job, packet)
    receipt = await submit_browser(route, job, profile, packet)
    assert "confirmed" in receipt and len(browser_mock["posts"]) == 1


def hosted_form():
    return """<h1>Software Engineer</h1>
        <form method="post" action="/submit" enctype="multipart/form-data">
        <label>First<input name="first_name"></label>
        <label>Last<input name="last_name"></label>
        <label>Email*<input type="email" name="email"></label>
        <label>Available from<span>*</span><input name="available_from"></label>
        <label>How did you hear about us?*<select name="source">
          <option value="">Please select</option><option value="li">LinkedIn</option></select></label>
        <label>I uploaded my transcript and my grades in the document section.*<select name="grades">
          <option value="">Please select</option><option value="yes">Yes</option></select></label>
        <input hidden type="file" name="documents.cv" aria-label="Upload CV">
        <div role="group" aria-labelledby="cert"><span id="cert">Certificate*</span>
          <input hidden multiple type="file" name="documents.certificate" aria-label="Upload Certificate"></div>
        <input hidden type="file" name="documents.cover-letter" aria-label="Upload Cover letter">
        <button type="submit">Submit Application</button></form>"""


@pytest.mark.parametrize("general_slot", [False, True])
async def test_adaptive_browser_from_telegram_to_receipt(workspace, job, store, browser_mock, monkeypatch, general_slot):
    import asyncio
    from unittest.mock import AsyncMock

    from jobbot.engine import Engine
    from jobbot.telegram import Bot

    workspace.config.routes = []
    workspace.config.applications.mode = "auto"
    workspace.config.applications.adaptive_forms = True
    monkeypatch.setenv("JOBBOT_LIVE", "1")
    profile = workspace.profile()
    profile.answers.update(first_name="Test", last_name="Applicant")
    workspace.path("profile.json").write_text(profile.model_dump_json())
    workspace.path("grades.pdf").write_bytes(b"%PDF-1.4 test grades")
    workspace.path("documents.json").write_text(
        '{"documents":[{"kind":"transcript","path":"grades.pdf","enabled":true}]}')
    browser_mock["form"] = hosted_form()
    if general_slot:
        browser_mock["form"] = hosted_form().replace(
            'name="documents.cover-letter" aria-label="Upload Cover letter"',
            'name="documents.other" aria-label="Other (Optional)"')
    job = job.model_copy(update={"source": "LinkedIn", "url": "https://www.linkedin.com/jobs/view/42/",
                                 "apply_url": "", "description": "Software engineering."})
    bot = Bot(AsyncMock(chat_id=123), Engine(workspace, store), store)
    job_id = store.add(job)
    employer = job.model_copy(update={"source": "Employer", "url": "https://example.jobs.personio.com/job/123"})
    assert store.add(employer) == job_id
    await bot.engine.prepare(job_id)
    row = store.get(job_id)
    assert row["status"] == "needs_input" and "Available from" in row["reason"]
    assert not browser_mock["posts"]
    await bot.inbox.show(row, answering=True)
    await bot.handle({"message": {"chat": {"id": 123, "type": "private"}, "text": "May 2027"}})
    await asyncio.gather(*bot.background)
    assert store.get(job_id)["status"] == "submitted"
    assert row["packet"] == store.get(job_id)["packet"]
    await bot.deliver_notifications()
    assert bot.telegram.document.await_count == 4
    assert bot.telegram.document.await_args.args[0].name == "submission_confirmation.png"
    await bot.engine.scan()
    assert len(browser_mock["posts"]) == 1
    data = browser_mock["posts"][0]
    if general_slot:
        assert b'name="documents.other"; filename="motivation_letter.pdf"' in data
    for part in [b"May 2027", profile.email.encode(), b"cv.pdf", b"transcript.pdf", b"motivation_letter.pdf",
                 b'name="source"\r\n\r\nli', b'name="grades"\r\n\r\nyes']:
        assert part in data


@pytest.mark.parametrize("old,new,reason", [
    ("Software Engineer", "Sales Manager", "title"),
    ('action="/submit"', 'action="https://other.example.com/"', "different host"),
    ('type="submit"', 'type="submit" formaction="https://other.example.com/"', "different website"),
])
async def test_adaptive_rejects_mismatched_destination(workspace, job, profile, browser_mock, old, new, reason):
    packet, route = packet_and_route(workspace, job, profile)
    route.adaptive = True
    browser_mock["form"] = hosted_form().replace(old, new)
    with pytest.raises(MissingInformation, match=reason):
        await submit_browser(route, job, profile, packet)
    assert not browser_mock["posts"]


def adaptive_route():
    return Route(name="Test public form", kind="browser", host="careers.example.com", adaptive=True,
                 match_document_labels=True, enabled=True, success_selector="#success")


async def test_personio_recovers_before_entry_and_submit_once(workspace, job, profile, browser_mock):
    job.title = "Working Student Software Engineer"
    job.apply_url = "https://example.jobs.personio.de/job/111/apply?language=en"
    packet, _ = packet_and_route(workspace, job, profile)
    route = adaptive_route().model_copy(update={"host": "example.jobs.personio.de"})
    browser_mock["temporary_outage"] = True
    browser_mock["form"] = """<h1>Working Student Software Engineer - App Growth (m/f/d)</h1>
    <form method="post" action="/submit" enctype="multipart/form-data">
    <input name="email" type="email" required><input name="cv" type="file" required>
    <input name="cover_letter" type="file"><button type="submit">Submit Application</button></form>"""
    receipt = await submit_browser(route, job, profile, packet)
    assert "confirmed" in receipt and len(browser_mock["posts"]) == 1
    assert profile.email.encode() in browser_mock["posts"][0]


async def test_greenhouse_searchable_dropdown_then_one_confirmed_submit(workspace, job, profile, browser_mock):
    from jobbot.applications import RequiredAnswer

    packet, _ = packet_and_route(workspace, job, profile)
    route = adaptive_route()
    browser_mock["form"] = """<h1>Software Engineer</h1>
    <form method="post" action="/send" enctype="multipart/form-data">
    <label for="resume">Attach</label><input id="resume" name="resume" type="file">
    <label for="cover_letter">Attach</label><input id="cover_letter" name="letter" type="file">
    <label for="choice">Can you work on site? *</label>
    <div class="select__value-container"><input id="choice" role="combobox" aria-required="true"
         onclick="document.getElementById('items').hidden=false">
    <span class="select__single-value" id="selected"></span></div>
    <input type="hidden" name="selection" id="value">
    <div role="listbox" id="items" hidden>
      <div role="option" onclick="document.getElementById('selected').innerText='Yes';
      document.getElementById('value').value='Yes';this.parentNode.hidden=true">Yes</div>
      <div role="option">No</div>
    </div><button type="submit">Submit application</button></form>"""
    with pytest.raises(RequiredAnswer) as exc:
        await submit_browser(route, job, profile, packet)
    request = exc.value.request
    assert request.choices == ["Yes", "No"] and not browser_mock["posts"]
    profile.answers[request.reference.removeprefix("answers.")] = "Yes"
    assert "confirmed" in await submit_browser(route, job, profile, packet)
    assert len(browser_mock["posts"]) == 1
    assert b"Yes" in browser_mock["posts"][0] and b"cv.pdf" in browser_mock["posts"][0]


async def test_radio_and_scoped_consent_then_inline_letter(workspace, job, profile, browser_mock):
    from jobbot.applications import RequiredAnswer

    packet, _ = packet_and_route(workspace, job, profile)
    route = adaptive_route()
    browser_mock["form"] = """<h1>Software Engineer</h1>
    <form method="post" action="/send" enctype="multipart/form-data">
    <input name="resume" type="file"><label>Cover letter<textarea name="letter"></textarea></label>
    <fieldset><legend>Enrolled?</legend>
    <label><input type="radio" name="student" required value="Y">Yes</label>
    <label><input type="radio" name="student" value="N">No</label></fieldset>
    <label><input type="checkbox" name="consent" required>I agree to the privacy policy</label>
    <button type="submit">Submit application</button></form>"""
    for answer in ["Yes", "I agree for this application"]:
        with pytest.raises(RequiredAnswer) as exc:
            await submit_browser(route, job, profile, packet)
        req = exc.value.request
        assert answer in req.choices and not browser_mock["posts"]
        profile.answers[req.reference.removeprefix("answers.")] = answer
    receipt = await submit_browser(route, job, profile, packet)
    assert packet.inline_letter and "entered as text" in receipt and len(browser_mock["posts"]) == 1
    assert b"Test Applicant" in browser_mock["posts"][0]
    with pytest.raises(RequiredAnswer) as exc:
        await submit_browser(route, job.model_copy(update={"url": job.url+"2"}), profile, packet)
    assert "privacy policy" in exc.value.request.question and len(browser_mock["posts"]) == 1


async def test_assisted_page_never_advances_or_submits(workspace, job, profile, browser_mock):
    from jobbot.assisted import fill_visible

    packet, _ = packet_and_route(workspace, job, profile)
    browser_mock["form"] = """<form method="post"><label>Full name<input name="name"></label>
    <label>Email<input type="email" name="email"></label>
    <input name="cv" type="file"><input type="file" name="cover_letter">
    <input name="other" value="keep"><button type="submit">Next</button></form>"""
    async with playwright_api.async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            context = await browser.new_context()
            page = await context.new_page()
            await page.goto("https://jobs.siemens.com/test")
            assert await fill_visible(page, "jobs.bmwgroup.com", profile, packet) == 0
            assert await fill_visible(page, "jobs.siemens.com", profile, packet) == 4
            assert await page.locator("[name=email]").input_value() == profile.email
            assert await page.locator("[name=other]").input_value() == "keep"
            assert not browser_mock["posts"]
        finally:
            await browser.close()


async def test_post_without_confirmation_is_uncertain(workspace, job, profile, browser_mock, monkeypatch):
    from jobbot.applications import DeliveryUncertain

    packet, route = packet_and_route(workspace, job, profile)
    route.success_selector = "#missing-confirmation"
    monkeypatch.setattr("jobbot.applications.CONFIRMATION_SECONDS", 0.1)
    with pytest.raises(DeliveryUncertain, match="no success confirmation"):
        await submit_browser(route, job, profile, packet)
    assert len(browser_mock["posts"]) == 1
    assert not (Path(packet.directory) / "receipt.txt").exists()


async def test_blocked_live_form_before_ai_questions(workspace, job, store, browser_mock, monkeypatch):
    from unittest.mock import AsyncMock

    from jobbot.engine import Engine

    workspace.config.routes = []
    workspace.config.applications.mode = "auto"
    workspace.config.applications.adaptive_forms = True
    monkeypatch.setenv("JOBBOT_LIVE", "1")
    plan = AsyncMock()
    monkeypatch.setattr("jobbot.engine.Planner.plan", plan)
    browser_mock["form"] = hosted_form().replace("<form ", '<input type="password"><form ')
    jid = store.add(job.model_copy(update={"apply_url": "https://example.jobs.personio.com/job/123"}))
    await Engine(workspace, store).prepare(jid)
    row = store.get(jid)
    assert row["status"] == "manual" and "login" in row["reason"]
    assert not browser_mock["posts"] and not row["packet"]
    plan.assert_not_awaited()
