"""Owner-operated application window for multi-page company portals."""
from __future__ import annotations

import re
from contextlib import suppress
from urllib.parse import urlsplit

from .browser_forms import CONTACT, FIELD_INFO, same_site
from .employer import INDEXED_PORTALS, PORTAL_HOSTS, indexed_portal, words

PORTALS = {
    "jobs.siemens.com": {"jobs.siemens.com", "siemens.avature.net"},
    **{host: {host} for host in PORTAL_HOSTS if host != "jobs.siemens.com"},
}


class PortalWindow:
    def __init__(self):
        self.job_id = ""
        self.context = self.browser = self.runtime = None
        self.origin = ""

    async def close(self):
        if self.browser:
            with suppress(Exception):
                await self.browser.close()
        if self.runtime:
            with suppress(Exception):
                await self.runtime.stop()
        self.__init__()

    async def open(self, job_id, url):
        host = urlsplit(url).hostname
        if (host not in PORTALS or not same_site(url, host)
                or host in INDEXED_PORTALS and not indexed_portal(url)):
            raise ValueError("This window requires a supported employer posting URL.")
        if self.context and self.context.pages:
            raise ValueError(f"Close the previous window first with /close {self.job_id}.")
        await self.close()
        try:
            from playwright.async_api import async_playwright
            self.runtime = await async_playwright().start()
            self.browser = await self.runtime.chromium.launch(headless=False)
            self.context = await self.browser.new_context()
            page = await self.context.new_page()
            await page.goto(url, wait_until="domcontentloaded", timeout=35000)
            self.origin = host
            self.job_id = job_id
        except Exception:
            await self.close()
            raise ValueError("Cannot open the local window. Install Playwright Chromium and check the link.") from None

    async def fill(self, job_id, profile, packet):
        if job_id != self.job_id or not self.context or not self.context.pages:
            raise ValueError("Open the employer window with /assist ID first.")
        page = self.context.pages[-1]
        host = urlsplit(page.url).hostname
        if host not in PORTALS[self.origin] or not same_site(page.url, host):
            raise ValueError("This page is outside the supported employer domains. Complete it yourself.")
        if host == "jobs.smartrecruiters.com" and not indexed_portal(page.url):
            raise ValueError("Only Bosch posting pages are supported on this shared domain.")
        if await page.locator("input[type=password]:visible, iframe[src*='captcha']").count():
            raise ValueError("Complete the login or challenge yourself before using /fill.")
        count = await fill_visible(page, host, profile, packet)
        return (f"Filled {count} fields on {host}. Check the values and attachments. "
                "You control Next and Submit. No submission was attempted by JobBot.")


async def fill_visible(page, host, profile, packet):
    """Fill empty, unambiguous fields once. Do not select consent, advance or submit."""
    packet.verify()
    files = {a.kind: a.path for a in packet.attachments}
    candidates = {}
    for field in await page.locator("input:visible, textarea:visible").all():
        if not await field.is_editable() or not await field.is_enabled():
            continue
        info = await field.evaluate(FIELD_INFO)
        if info["value"]:
            continue
        label = words(info["label"].replace("_", " ")).removesuffix(" required")
        kind = None
        if info["type"] in {"text", "email", "tel"}:
            kind = CONTACT.get(label)
        elif info["type"] == "file":
            if re.search(r"\b(cv|resume|lebenslauf)\b", label):
                kind = "cv"
            elif re.search("cover letter|anschreiben|motivation letter", label):
                kind = "motivation_letter"
        if kind:
            candidates.setdefault(kind, []).append(field)
    if "email" in candidates and len(candidates) == 1:
        return 0  # Could be the first stage of a sign-in flow.
    count = 0
    for kind, fields in candidates.items():
        if len(fields) != 1 or not same_site(page.url, host):
            continue
        field = fields[0]
        action = await field.evaluate("e => e.form?.action || location.href")
        if not same_site(action, host):
            continue
        if kind in files:
            await field.set_input_files(files[kind], timeout=5000)
        else:
            value = getattr(profile, kind, "") or profile.answers.get(kind)
            if not value:
                continue
            await field.fill(value, timeout=5000)
        count += 1
    return count
