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
                                    body='<html><body><div id="success">Application received</div></body></html>')
            else:
                body = '''<html><body>''' + state["captcha"] + '''
                <form id="application" method="post" action="/submit" enctype="multipart/form-data">
                <input name="name" required><input name="email" type="email" required>
                <input name="cv" type="file" required><input name="letter" type="file" required>
                ''' + state["extra"] + '''<button type="submit">Apply</button></form></body></html>'''
                await route.fulfill(status=200, content_type="text/html", body=body)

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


async def test_real_browser_does_not_bypass_captcha(workspace, job, profile, browser_mock):
    browser_mock["captcha"] = '<div class="g-recaptcha">Manual challenge</div>'
    packet, route = packet_and_route(workspace, job, profile)
    with pytest.raises(MissingInformation, match="CAPTCHA"):
        await submit_browser(route, job, profile, packet)
    assert not browser_mock["posts"]

