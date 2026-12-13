from __future__ import annotations

import asyncio
import hashlib
import json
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
from .experience import saved_experience
from .models import InputRequest, Job, Packet, Profile, normalized
from .tailoring import DOCUMENT_HINTS


CONFIRMATION_SECONDS = 30


class DeliveryUncertain(RuntimeError):
    """An external side effect may have happened; never automatically retry."""


class RequiredUpload(MissingInformation):
    def __init__(self, kind: str):
        self.kind = kind
        super().__init__(f"The form requires a file for {kind}.")


class RequiredAnswer(MissingInformation):
    def __init__(self, question: str, reference: str, choices: list[str] | None = None):
        self.request = InputRequest(kind="field", question=question, reference=reference, choices=choices or [])
        super().__init__(question)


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
        if reference.startswith(("answers.", "profile.")):
            raise RequiredAnswer(f"Missing answer: {reference}", reference)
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
    if packet.manual_only:
        raise MissingInformation("Manual documents cannot be submitted automatically. Recheck with /retry ID.")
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
        for value in route.selects.values():
            if value.startswith(("answers.", "profile.")):
                field_value(value, profile, job, packet)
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


async def fill_required_answers(form, route: Route, job: Job, profile: Profile):
    """Ask about visible, required native fields. Consent controls stay explicitly configured."""
    for field in await form.locator("input:required, textarea:required, select:required").all():
        if not await field.is_visible() or not await field.is_enabled():
            continue
        info = await field.evaluate("""el => ({
            type: el.type, name: el.name || el.id, value: el.value,
            label: el.getAttribute('aria-label') || Array.from(el.labels || [], label =>
                Array.from(label.childNodes).filter(node => node !== el)
                    .map(node => node.textContent).join(' ')).join(' ').trim(),
            choices: Array.from(el.options || []).filter(o => o.value && !o.disabled).map(o => o.label)
        })""")
        if info["value"] or info["type"] not in {"text", "textarea", "number", "tel", "date", "url",
                                                 "email", "select-one"}:
            continue
        await fill_answer(field, info, route, job, profile)


def form_answer(info, route: Route, job: Job, profile: Profile, known: str = ""):
    question = info["label"] or info["name"]
    if not question or len(question) > 400:
        raise MissingInformation("A required form field has no usable label.")
    if info["type"] == "date":
        question += " (YYYY-MM-DD)"
    elif info["type"] == "number":
        question += " (number only)"
    identity = [route.host, job.company, info["name"], question, info["type"], info["choices"]]
    if info["type"] == "checkbox" or re.search(r"applied|previous application|beworben", question, re.I):
        identity.append(job.url)
    key = "form_" + hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    answer = profile.answers.get(key) or known
    if not answer and info["type"] in {"text", "textarea"} and not info["choices"]:
        answer = saved_experience(question, profile)
    choices = info["choices"] if len(info["choices"]) <= 500 else []
    if not answer or info["choices"] and answer not in info["choices"]:
        hint = " Type the exact option shown by the employer." if info["choices"] and not choices else ""
        raise RequiredAnswer(question + hint, f"answers.{key}", choices)
    return answer, question, key


async def fill_answer(field, info, route: Route, job: Job, profile: Profile, known: str = ""):
    answer, question, key = form_answer(info, route, job, profile, known)
    try:
        if info["type"] == "select-one":
            await field.select_option(label=answer)
        else:
            await field.fill(answer)
    except Exception as exc:
        raise RequiredAnswer(f"Check your answer for {question}", f"answers.{key}", info["choices"]) from exc
    if not await field.evaluate("el => el.checkValidity()"):
        raise RequiredAnswer(f"Check your answer for {question}", f"answers.{key}", info["choices"])


async def open_form(page, route: Route, job: Job):
    """Inspect navigation and controls without giving the page applicant data."""
    from .browser_forms import application_form, load_posting, same_site

    await load_posting(page, job.apply_url or job.url, route.host, "load" if route.adaptive else "domcontentloaded")
    if route.adaptive:
        form = await application_form(page, route, job)
    else:
        form = page.locator(route.form_selector)
    captcha = page.locator(
        "iframe[src*='recaptcha'],iframe[src*='hcaptcha'],.h-captcha,.g-recaptcha,[name='cf-turnstile-response']"
    )
    if await captcha.count() or await page.locator("input[type='password']").count():
        raise MissingInformation("Application requires a CAPTCHA or login; complete it manually")
    if await form.count() != 1:
        raise MissingInformation("Configured application form was not uniquely found")
    action = await form.evaluate("form => form.action")
    if action and (urlsplit(action).hostname != route.host or route.adaptive and not same_site(action, route.host)):
        raise MissingInformation("Form submits to a different host; this route needs to be updated")
    button = form.locator(route.submit_selector)
    if route.adaptive:
        button = form.get_by_role("button", name=re.compile(
            r"^(submit( (my |your )?application)?|send application|apply( now)?|"
            r"bewerbung (absenden|abschicken)|jetzt bewerben)$", re.I))
        if await button.count() != 1:
            raise MissingInformation("Could not identify one final application button.")
        target = await button.evaluate("el => el.hasAttribute('formaction') ? el.formAction : el.form.action")
        if not same_site(target, route.host):
            raise MissingInformation("The submit button points to a different website.")
    return form, button, captcha


async def preflight(job: Job):
    """Check a public application before asking for facts or spending AI calls."""
    try:
        from playwright.async_api import async_playwright
        from .browser_forms import FIELD_INFO, letter_field, other_documents, requested_uploads

        route = Route(name="Check employer form", host=urlsplit(job.apply_url).hostname,
                      kind="browser", adaptive=True, enabled=True)
        async with async_playwright() as runtime:
            browser = await runtime.chromium.launch(headless=True)
            try:
                context = await browser.new_context()
                page = await context.new_page()
                page.set_default_timeout(12000)
                form, _, _ = await open_form(page, route, job)
                fields = [await field.evaluate(FIELD_INFO) for field in
                          await form.locator("input[type=file], textarea, select").all()
                          if await field.is_enabled()]
                if not any(letter_field(info, route.host) or other_documents(info, route.host) for info in fields):
                    raise MissingInformation("No place to attach or enter your motivation letter.")
                return requested_uploads(fields)
            finally:
                await browser.close()
    except MissingInformation:
        raise
    except Exception as exc:
        raise MissingInformation(f"Cannot inspect the employer form ({type(exc).__name__}). "
                                 "Check Chromium and the posting, then use /retry ID.") from exc


async def submit_browser(route: Route, job: Job, profile: Profile, packet: Packet, *,
                         ai=None, live_issues=None) -> str:
    try:
        from playwright.async_api import async_playwright
    except ImportError as exc:
        raise MissingInformation("Install browser support: pip install -e .[browser]") from exc
    directory = Path(packet.directory)
    attempted = False
    async with async_playwright() as playwright:
        try:
            browser = await playwright.chromium.launch(headless=route.headless)
            context = await browser.new_context()
            page = await context.new_page()
        except Exception as exc:
            raise MissingInformation("Could not start Chromium. Run python -m playwright install chromium.") from exc
        page.set_default_timeout(15000)
        try:
            form, button, captcha = await open_form(page, route, job)
            if route.adaptive:
                from .browser_forms import check_identity, fill_application, same_site

                letter_as_text = await fill_application(form, route, job, profile, packet, ai, live_issues)
            else:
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
                await fill_required_answers(form, route, job, profile)
            invalid = await form.evaluate("""form => Array.from(form.elements)
                .filter(el => el.willValidate && !el.checkValidity())
                .map(el => el.name || el.id || el.tagName)""")
            if invalid:
                raise MissingInformation("Unanswered or invalid required fields: " + ", ".join(invalid))
            aria_missing = await form.locator("[aria-required='true']").evaluate_all("""els => els
                .filter(el => !(el.value || el.textContent || '').trim() &&
                    !el.closest('.select__value-container')?.querySelector('.select__single-value,.select__multi-value') &&
                    el.getAttribute('aria-checked') !== 'true')
                .map(el => el.getAttribute('aria-label') || el.id || el.tagName)""")
            if aria_missing:
                raise MissingInformation("Unanswered required custom fields: " + ", ".join(aria_missing))
            if route.success_selector and await page.locator(route.success_selector).is_visible():
                raise MissingInformation("Success selector is already visible before submitting; refine it")
            if route.success_url_contains and route.success_url_contains in page.url:
                raise MissingInformation("Success URL already matches before submitting; refine it")
            await page.screenshot(path=str(directory / "before_submission.png"), full_page=True)
            if route.adaptive:
                # Waiting for the button to become actionable must not count as a submission attempt.
                await button.click(trial=True, timeout=15000)
                await check_identity(page, job)
                target = await button.evaluate("el => el.hasAttribute('formaction') ? el.formAction : el.form.action")
                if not same_site(page.url, route.host) or not same_site(target, route.host) or await captcha.count():
                    raise MissingInformation("The form destination changed or a challenge appeared.")
                if live_issues and live_issues():
                    raise MissingInformation("Submission paused before clicking Submit.")
            packet.verify()
            attempted = True
            await button.click(timeout=20000)
            deadline = asyncio.get_running_loop().time() + CONFIRMATION_SECONDS
            while asyncio.get_running_loop().time() < deadline:
                selector_ok = bool(route.success_selector) and await page.locator(route.success_selector).is_visible()
                url_ok = bool(route.success_url_contains) and route.success_url_contains in page.url
                if selector_ok or url_ok:
                    if route.adaptive and not same_site(page.url, route.host):
                        raise DeliveryUncertain("The confirmation opened on a different site. Check before retrying.")
                    await page.screenshot(path=str(directory / "submission_confirmation.png"), full_page=True)
                    location = urlsplit(page.url)._replace(query="", fragment="").geturl()
                    receipt = f"Employer form confirmed submission at {location}"
                    if route.adaptive and letter_as_text:
                        packet.inline_letter = True
                        receipt += " The motivation letter was entered as text."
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


async def submit(route: Route, job: Job, profile: Profile, packet: Packet, *, ai=None, live_issues=None) -> str:
    validate_route(route, profile, job, packet)
    if route.kind == "email":
        return await asyncio.to_thread(send_email, route, job, profile, packet)
    return await submit_browser(route, job, profile, packet, ai=ai, live_issues=live_issues)

