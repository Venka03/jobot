"""Find the public employer application without sending applicant data."""
from __future__ import annotations

import re
from urllib.parse import parse_qs, urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup

from .documents import MissingInformation
from .matching import region_matches
from .models import Job, normalized
from .sources import Fetcher, public_url

INDEXED_PORTALS = {
    "jobs.smartrecruiters.com": r"/BoschGroup/\d+(?:-[^/]+)?/?",
    "jobs.infineon.com": r"/careers/job/\d+/?",
    "apply.careers.microsoft.com": r"/careers/job/\d+/?",
    "nvidia.wd5.myworkdayjobs.com": r"/(?:[a-z]{2}-[a-z]{2}/)?nvidiaexternalcareersite/job/.+",
    "ag.wd3.myworkdayjobs.com": r"/(?:[a-z]{2}-[a-z]{2}/)?airbus/job/.+",
}
PORTAL_HOSTS = {"jobs.bmwgroup.com", "jobs.siemens.com", "jobs.mtu.de", "jobs.sap.com",
                "careers.allianz.com", *INDEXED_PORTALS}


def indexed_portal(value):
    try:
        parts = urlsplit(employer_url(value))
    except ValueError:
        return ""
    pattern = INDEXED_PORTALS.get(parts.hostname)
    if not pattern or not re.fullmatch(pattern, parts.path, re.I):
        return ""
    return parts._replace(query="", fragment="").geturl()


def words(value: str) -> str:
    return " ".join(re.findall(r"[\w+#]+", normalized(value)))


def employer_url(value: str) -> str:
    try:
        parts = urlsplit(public_url(value))
        if (parts.port not in {None, 443} or not parts.hostname or "." not in parts.hostname
                or "\\" in value or any(char.isspace() for char in value)
                or parts.hostname.endswith(".linkedin.com") or parts.hostname == "linkedin.com"):
            raise ValueError
    except ValueError:
        raise ValueError("Send the employer’s public HTTPS application link.") from None
    return value


def external_apply(value: str) -> str:
    """Unwrap only a LinkedIn external application URL, without visiting the redirect."""
    try:
        parts = urlsplit(value)
        if (parts.scheme == "https" and parts.hostname in {"www.linkedin.com", "linkedin.com"}
                and parts.path.rstrip("/") == "/jobs/view/externalApply"):
            return employer_url(parse_qs(parts.query).get("url", [""])[0])
    except ValueError:
        return ""
    return value


def hosted_url(value: str) -> str:
    """Only recognize individual job pages, never an entire board or a redirect endpoint."""
    try:
        parts = urlsplit(employer_url(value))
    except ValueError:
        return ""
    host = parts.hostname
    if host in {"jobs.ashbyhq.com", "jobs.eu.ashbyhq.com"}:
        match = re.fullmatch(r"/([\w.-]+)/([0-9a-fA-F-]{36})(?:/application)?/?", parts.path)
        if match:
            return f"https://{host}/{match[1]}/{match[2]}/application"
    if re.fullmatch(r"[a-z0-9-]+\.jobs\.personio\.(?:com|de)", host):
        match = re.fullmatch(r"/job/(\d+)(?:/apply)?/?", parts.path)
        if match:
            return f"https://{host}/job/{match[1]}/apply?language=en"
    if host in {"jobs.lever.co", "jobs.eu.lever.co"}:
        match = re.fullmatch(r"/([\w-]+)/([\w-]+)(?:/apply)?/?", parts.path)
        if match:
            return f"https://{host}/{match[1]}/{match[2]}/apply"
    if host in {"boards.greenhouse.io", "job-boards.greenhouse.io", "job-boards.eu.greenhouse.io"}:
        if host == "boards.greenhouse.io":
            host = "job-boards.greenhouse.io"
        if re.fullmatch(r"/[\w-]+/jobs/\d+/?", parts.path):
            return f"https://{host}{parts.path.rstrip('/')}"
    return ""


async def public_page(client: httpx.AsyncClient, url: str) -> BeautifulSoup | None:
    try:
        result = await Fetcher(client).get(url)
        if result.status_code == 200 and len(result.content) <= 4_000_000:
            return BeautifulSoup(result.content, "html.parser")
    except (ValueError, httpx.HTTPError):
        pass
    return None


async def discover_employer(job: Job, client: httpx.AsyncClient) -> str:
    direct = hosted_url(job.apply_url) or hosted_url(job.url)
    if direct:
        return direct
    if job.easy_apply:
        return ""
    # Public posting pages sometimes link to the employer via a LinkedIn redirect.
    landing = external_apply(job.apply_url or job.url)
    if hosted_url(landing):
        return hosted_url(landing)
    page = await public_page(client, landing)
    candidates = set()
    for link in page.select("a[href]") if page else []:
        target = urljoin(landing, link["href"])
        if external_apply(target) == target and not re.search(r"apply|bewerben", link.get_text(" ", strip=True), re.I):
            continue
        hosted = hosted_url(external_apply(target))
        if hosted:
            candidates.add(hosted)
    for frame in page.select("iframe[src]") if page else []:
        hosted = hosted_url(urljoin(landing, frame["src"]))
        if hosted:
            candidates.add(hosted)
    if len(candidates) == 1:
        return candidates.pop()
    if candidates:
        raise MissingInformation("Multiple employer forms found. Choose the exact employer link.")

    # Logged-out LinkedIn pages can hide the link. Match an exact employer, title and
    # location on the public Personio board before using a discovered application.
    company = words(job.company)
    slug = re.sub(r" (?:gmbh|se|ag|inc|ltd)$", "", company).replace(" ", "-")
    if not re.fullmatch(r"[a-z0-9-]{1,63}", slug):
        return ""
    for domain in ("com", "de"):
        board = f"https://{slug}.jobs.personio.{domain}/?language=en"
        page = await public_page(client, board)
        if not page or not page.title or words(page.title.get_text()) not in {
                f"jobs at {company}", f"jobs bei {company}", company}:
            continue
        candidates = set()
        for link in page.select('a[href*="/job/"]'):
            title = link.select_one("h2, h3, .jb-title")
            if not title or words(title.get_text(" ", strip=True)) != words(job.title):
                continue
            location = link.get_text(" ", strip=True)
            city = re.split("[,;]", job.location, maxsplit=1)[0].strip()
            if not city or not region_matches(location, city):
                continue
            target = hosted_url(urljoin(board, link["href"]))
            if target and urlsplit(target).hostname == urlsplit(board).hostname:
                candidates.add(target)
        if len(candidates) == 1:
            return candidates.pop()
        if len(candidates) > 1:
            raise MissingInformation("Multiple matching jobs on the employer board. Provide the exact form link.")
    return ""
