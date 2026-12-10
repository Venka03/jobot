from __future__ import annotations

import asyncio
import mimetypes
import os
import re
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import make_msgid
from pathlib import Path
from urllib.parse import urlsplit

from .config import Route
from .documents import MissingInformation
from .models import Job, Packet, Profile, normalized
from .tailoring import DOCUMENT_HINTS


class DeliveryUncertain(RuntimeError):
    """An external side effect may have happened; never automatically retry."""


class RequiredUpload(MissingInformation):
    def __init__(self, kind: str):
        self.kind = kind
        super().__init__(f"The form requires a file for {kind}.")


def route_for(job: Job, routes: list[Route], greenhouse_forms: bool = False) -> Route | None:
    apply_host = urlsplit(job.apply_url or job.url).hostname
    offer_host = urlsplit(job.url).hostname
    matches = [route for route in routes if route.enabled and
               (route.host == apply_host or route.kind == "email" and route.host == offer_host)]
    if len(matches) > 1:
        raise MissingInformation("Multiple application routes match this offer; choose one in config.toml")
    if matches:
        return matches[0]
    target = urlsplit(job.apply_url or job.url)
    if (greenhouse_forms and target.hostname in {"job-boards.greenhouse.io", "job-boards.eu.greenhouse.io"}
            and re.fullmatch(r"/[a-zA-Z0-9_-]+/jobs/\d+/?", target.path)):
        return Route(name="Greenhouse hosted application", host=target.hostname, enabled=True, kind="browser",
                     match_document_labels=True, form_selector="form:has(input#resume)", submit_selector="button[type=submit]",
                     success_selector="text=/thank you for applying|your application has been received/i",
                     fields={"#first_name": "profile.first_name", "#last_name": "profile.last_name",
                             "#email": "profile.email"},
                     files={"input#resume": "cv", "input#cover_letter": "motivation_letter"})
    return None


def field_value(reference: str, profile: Profile, job: Job, packet: Packet) -> str:
    if reference.startswith("answers."):
        value = profile.answers.get(reference.removeprefix("answers."), "")
    elif reference in {"profile.first_name", "profile.last_name"}:
        value = profile.answers.get(reference.removeprefix("profile."), "")
    elif reference in {"profile.full_name", "profile.email", "profile.phone", "profile.city"}:
        value = getattr(profile, reference.removeprefix("profile."))
    elif reference == "letter_text":
        value = packet.letter_text
    elif reference in {"job.title", "job.url"}:
        value = getattr(job, reference.removeprefix("job."))
    else:
        raise MissingInformation(f"Unsupported form field reference: {reference}")
    if not value.strip() or "REPLACE_" in value.upper():
        raise MissingInformation(f"Missing answer: {reference}")
    return value


def smtp_settings() -> tuple[str, int, str, str, str, str]:
    host = os.environ.get("SMTP_HOST", "")
    username = os.environ.get("SMTP_USERNAME", "")
    password = os.environ.get("SMTP_PASSWORD", "")
    sender = os.environ.get("SMTP_FROM", "")
    security = os.environ.get("SMTP_SECURITY", "starttls")
    if not host or not sender:
        raise MissingInformation("SMTP_HOST and SMTP_FROM must be configured")
    if security not in {"starttls", "ssl", "plain"}:
        raise MissingInformation("SMTP_SECURITY must be starttls, ssl, or plain")
    if security == "plain" and host not in {"localhost", "127.0.0.1", "::1"}:
        raise MissingInformation("Unencrypted SMTP is restricted to a local test server")
    if bool(username) != bool(password):
        raise MissingInformation("SMTP_USERNAME and SMTP_PASSWORD must both be configured")
    return host, int(os.environ.get("SMTP_PORT") or (465 if security == "ssl" else 587)), \
        username, password, sender, security


def validate_route(route: Route, profile: Profile, job: Job, packet: Packet):
    packet.verify()
    if route.kind == "email":
        if not re.fullmatch(r"[^\s@<>]+@[^\s@<>]+\.[^\s@<>]+", route.recipient):
            raise MissingInformation("A valid recipient must be explicitly configured on the email route")
        smtp_settings()
    else:
        if not route.success_selector and not route.success_url_contains:
            raise MissingInformation("Browser route needs a success selector or success URL")
        for reference in route.fields.values():
            field_value(reference, profile, job, packet)
        kinds = {item.kind for item in packet.attachments}
        if not route.match_document_labels and not kinds <= set(route.files.values()):
            raise MissingInformation("Browser route has no upload mapping for: " +
                                     ", ".join(sorted(kinds - set(route.files.values()))))


def send_email(route: Route, job: Job, profile: Profile, packet: Packet) -> str:
    host, port, username, password, sender, security = smtp_settings()
    message = EmailMessage()
    message["From"] = sender
    message["To"] = route.recipient
    message["Reply-To"] = profile.email
    message["Subject"] = f"Application: {job.title} — {profile.full_name}"
    message["Message-ID"] = make_msgid(domain=sender.rsplit("@", 1)[-1])
    message.set_content(packet.letter_text + f"\n\nJob offer: {job.url}\n")
    for artifact in packet.attachments:
        path = Path(artifact.path)
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        main, sub = content_type.split("/", 1)
        message.add_attachment(path.read_bytes(), maintype=main, subtype=sub, filename=path.name)
    (Path(packet.directory) / "application.eml").write_bytes(message.as_bytes())
    connection = None
    transmitting = False
    try:
        context = ssl.create_default_context()
        connection = (smtplib.SMTP_SSL(host, port, timeout=30, context=context) if security == "ssl"
                      else smtplib.SMTP(host, port, timeout=30))
        if security == "starttls":
            connection.starttls(context=context)
        if username:
            connection.login(username, password)
        # No automatic network retries: SMTP can accept DATA then lose its reply.
        transmitting = True
        refused = connection.send_message(message)
        if refused:
            raise DeliveryUncertain("SMTP reported refused recipients; verify delivery before retrying")
        return f"SMTP accepted the message for delivery to {route.recipient}; Message-ID {message['Message-ID']}"
    except (smtplib.SMTPException, OSError) as exc:
        if transmitting:
            raise DeliveryUncertain("SMTP connection failed during delivery; check the sent message") from exc
        raise MissingInformation(f"SMTP connection/authentication failed ({type(exc).__name__})") from exc
    finally:
        if connection:
            # QUIT failures must not turn a successful send into a failed application.
            try:
                connection.quit()
            except (smtplib.SMTPException, OSError):
                connection.close()


async def upload_additional_files(form, route: Route, artifacts: dict):
    remaining = set(artifacts) - set(route.files.values())
    fields = form.locator("input[type=file]")
    for field in await fields.all():
        info = await field.evaluate("""el => ({
            filled: el.files.length > 0, required: el.required || el.getAttribute('aria-required') === 'true',
            name: el.name, label: el.getAttribute('aria-label') ||
                Array.from(el.labels || [], label => label.innerText).join(' ')
        })""")
        if info["filled"]:
            continue
        label = normalized(info["label"] or info["name"]).strip()
        words = re.sub(r"[^a-z0-9]+", " ", label).strip()
        kinds = {kind for kind in set(DOCUMENT_HINTS) | remaining
                 if any(term in words for term in [kind.replace("_", " "), *DOCUMENT_HINTS.get(kind, [])])}
        if len(kinds) > 1:
            raise MissingInformation(f"Ambiguous upload field: {label}. Configure an exact selector.")
        kind = next(iter(kinds), words.replace(" ", "_")[:60])
        if kind in remaining:
            await field.set_input_files(artifacts[kind].path)
            remaining.remove(kind)
        elif info["required"]:
            if not re.fullmatch(r"[a-z][a-z0-9_]{0,59}", kind) or kind in {"cv", "motivation_letter", "file"}:
                raise MissingInformation(f"Required file field needs an explicit upload mapping: {label}")
            raise RequiredUpload(kind)
    if remaining:
        raise MissingInformation("Form has no matching upload field for: " + ", ".join(sorted(remaining)))


async def submit_browser(route: Route, job: Job, profile: Profile, packet: Packet) -> str:
    try:
        from playwright.async_api import async_playwright
    except ImportError as exc:
        raise MissingInformation("Install browser support: pip install -e .[browser]") from exc
    directory = Path(packet.directory)
    attempted = False
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=route.headless)
        context = await browser.new_context()
        page = await context.new_page()
        page.set_default_timeout(15000)
        try:
            await page.goto(job.apply_url or job.url, wait_until="domcontentloaded", timeout=45000)
            if urlsplit(page.url).hostname != route.host:
                raise MissingInformation("Application redirected to a different host; configure its route")
            captcha = page.locator(
                "iframe[src*='recaptcha'],iframe[src*='hcaptcha'],.h-captcha,.g-recaptcha,[name='cf-turnstile-response']"
            )
            if await captcha.count() or await page.locator("input[type='password']").count():
                raise MissingInformation("Application requires a CAPTCHA or login; complete it manually")
            form = page.locator(route.form_selector)
            if await form.count() != 1:
                raise MissingInformation("Configured application form was not uniquely found")
            action = await form.evaluate("form => form.action")
            if action and urlsplit(action).hostname != route.host:
                raise MissingInformation("Form submits to a different host; this route needs to be updated")
            for selector, reference in route.fields.items():
                await form.locator(selector).fill(field_value(reference, profile, job, packet))
            artifacts = {artifact.kind: artifact for artifact in packet.attachments}
            for selector, kind in route.files.items():
                if kind not in artifacts:
                    raise MissingInformation(f"Upload mapping requires unavailable document: {kind}")
                await form.locator(selector).set_input_files(artifacts[kind].path)
            if route.match_document_labels:
                await upload_additional_files(form, route, artifacts)
            for selector, checked in route.checks.items():
                await form.locator(selector).set_checked(checked)
            for selector, value in route.selects.items():
                if value.startswith(("answers.", "profile.")):
                    value = field_value(value, profile, job, packet)
                await form.locator(selector).select_option(value)
            invalid = await form.evaluate("""form => Array.from(form.elements)
                .filter(el => el.willValidate && !el.checkValidity())
                .map(el => el.name || el.id || el.tagName)""")
            if invalid:
                raise MissingInformation("Unanswered or invalid required fields: " + ", ".join(invalid))
            aria_missing = await form.locator("[aria-required='true']").evaluate_all("""els => els
                .filter(el => !(el.value || el.textContent || '').trim() &&
                    el.getAttribute('aria-checked') !== 'true')
                .map(el => el.getAttribute('aria-label') || el.id || el.tagName)""")
            if aria_missing:
                raise MissingInformation("Unanswered required custom fields: " + ", ".join(aria_missing))
            if route.success_selector and await page.locator(route.success_selector).is_visible():
                raise MissingInformation("Success selector is already visible before submitting; refine it")
            if route.success_url_contains and route.success_url_contains in page.url:
                raise MissingInformation("Success URL already matches before submitting; refine it")
            await page.screenshot(path=str(directory / "before_submission.png"), full_page=True)
            packet.verify()
            attempted = True
            await form.locator(route.submit_selector).click(timeout=20000)
            deadline = asyncio.get_running_loop().time() + 30
            while asyncio.get_running_loop().time() < deadline:
                selector_ok = bool(route.success_selector) and await page.locator(route.success_selector).is_visible()
                url_ok = bool(route.success_url_contains) and route.success_url_contains in page.url
                if selector_ok or url_ok:
                    await page.screenshot(path=str(directory / "submission_confirmation.png"), full_page=True)
                    receipt = f"Employer form confirmed submission at {page.url}"
                    (directory / "receipt.txt").write_text(receipt, encoding="utf-8")
                    return receipt
                await asyncio.sleep(0.5)
            raise DeliveryUncertain("Submit was clicked, but no success confirmation appeared. Check manually.")
        except Exception as exc:
            try:
                await page.screenshot(path=str(directory / "application_state.png"), full_page=True)
            except Exception:
                pass
            if attempted and not isinstance(exc, DeliveryUncertain):
                raise DeliveryUncertain("Application outcome is uncertain after clicking submit") from exc
            if not attempted and not isinstance(exc, MissingInformation):
                raise MissingInformation(f"Browser preparation failed ({type(exc).__name__})") from exc
            raise
        finally:
            # Closing a browser must never erase a confirmed external submission.
            for resource in [context, browser]:
                try:
                    await resource.close()
                except Exception:
                    pass


async def submit(route: Route, job: Job, profile: Profile, packet: Packet) -> str:
    validate_route(route, profile, job, packet)
    if route.kind == "email":
        return await asyncio.to_thread(send_email, route, job, profile, packet)
    return await submit_browser(route, job, profile, packet)

