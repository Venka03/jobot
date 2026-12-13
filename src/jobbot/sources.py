from __future__ import annotations

import asyncio
import html
import ipaddress
import json
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qs, quote, urlencode, urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx
from bs4 import BeautifulSoup

from .config import SourceConfig
from .models import Job, require_https
from .titles import role_terms

USER_AGENT = "ZurichJobBot/0.1 (personal job search)"


def extra_city_searches(sources: list[SourceConfig], roles: list[str], cycle: int) -> list[SourceConfig]:
    """Rotate plain-text variants on setup-generated jobs.ch feeds without multiplying every scan."""
    cities = {}
    existing = {}
    for source in sources:
        if source.kind != "jsonld" or not source.url.startswith("https://www.jobs.ch/en/vacancies/?"):
            continue
        query = parse_qs(urlsplit(source.url).query)
        if set(query) != {"location", "term"}:
            continue
        city, term = query["location"][0], query["term"][0]
        if source.name != f"jobs.ch {city} {term}":
            continue
        existing.setdefault(city, set()).add(term.casefold())
        if source.enabled:
            cities[city] = source

    # Check the engineer/engineering pairs first, then rotate through the wider families.
    terms = {}
    for role in roles:
        variants = role_terms(role)
        if len(variants) > 1 and role.lower().endswith((" engineer", " engineering")):
            terms.setdefault(variants[1].casefold(), variants[1])
    for role in roles:
        for term in role_terms(role):
            terms.setdefault(term.casefold(), term)
    extra = []
    for city, source in cities.items():
        missing = [term for key, term in terms.items() if key not in existing[city]]
        for i in range(min(3, len(missing))):
            term = missing[(cycle * 3 + i) % len(missing)]
            query = urlencode({"location": city, "term": term})
            extra.append(source.model_copy(update={"name": f"jobs.ch {city} {term}",
                                                   "url": "https://www.jobs.ch/en/vacancies/?" + query}))
    return extra


def plain(value: str) -> str:
    return BeautifulSoup(html.unescape(value or ""), "html.parser").get_text(" ", strip=True)


def date(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        try:
            return parsedate_to_datetime(value)
        except (ValueError, TypeError):
            return None


def public_url(url: str) -> str:
    require_https(url)
    host = urlsplit(url).hostname or ""
    if host in {"localhost", "localhost.localdomain"} or host.endswith((".local", ".internal")):
        raise ValueError("Local network URLs are not job sources")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return url
    if not address.is_global:
        raise ValueError("Private IP addresses are not job sources")
    return url


class Fetcher:
    """Bounded GETs, robots rules, request spacing, and validated redirects."""

    def __init__(self, client: httpx.AsyncClient):
        self.client = client
        self.robots: dict[str, RobotFileParser] = {}
        self.last_request: dict[str, float] = {}

    async def _get(self, url: str) -> httpx.Response:
        for _ in range(6):
            public_url(url)
            origin = f"https://{urlsplit(url).netloc}"
            rules = self.robots.get(origin)
            delay = max(1, (rules.crawl_delay(USER_AGENT) or rules.crawl_delay("*") or 1)
                        if rules else 1)
            await asyncio.sleep(max(0, self.last_request.get(origin, 0) + delay - time.monotonic()))
            self.last_request[origin] = time.monotonic()
            async with self.client.stream("GET", url, headers={"User-Agent": USER_AGENT},
                                          follow_redirects=False) as response:
                if response.is_redirect:
                    url = urljoin(url, response.headers["location"])
                    # Redirect destinations must also permit crawling.
                    if urlsplit(url).path != "/robots.txt":
                        await self.allowed(url)
                    continue
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    data.extend(chunk)
                    if len(data) > 8_000_000:
                        raise ValueError("Job source response exceeds 8 MB")
                headers = response.headers.copy()
                # aiter_bytes has already decoded compressed HTTP responses.
                headers.pop("content-encoding", None)
                headers.pop("content-length", None)
                return httpx.Response(response.status_code, headers=headers,
                                      content=bytes(data), request=response.request)
        raise ValueError("Too many job source redirects")

    async def allowed(self, url: str) -> None:
        public_url(url)
        origin = f"https://{urlsplit(url).netloc}"
        if origin not in self.robots:
            response = await self._get(origin + "/robots.txt")
            rules = RobotFileParser(origin + "/robots.txt")
            if response.status_code == 404:
                rules.parse([])
            else:
                response.raise_for_status()
                rules.parse(response.text.splitlines())
            self.robots[origin] = rules
        if not self.robots[origin].can_fetch(USER_AGENT, url):
            raise ValueError("Source robots.txt disallows this URL")

    async def get(self, url: str) -> httpx.Response:
        await self.allowed(url)
        response = await self._get(url)
        response.raise_for_status()
        return response


def jsonld_jobs(document: str, page_url: str, source: SourceConfig) -> list[Job]:
    soup = BeautifulSoup(document, "html.parser")
    result: list[Job] = []

    def walk(value):
        if isinstance(value, list):
            for child in value:
                yield from walk(child)
        elif isinstance(value, dict):
            kind = value.get("@type", [])
            if kind == "JobPosting" or isinstance(kind, list) and "JobPosting" in kind:
                yield value
            else:
                for child in value.values():
                    if isinstance(child, (dict, list)):
                        yield from walk(child)

    for script in soup.select("script[type='application/ld+json']"):
        try:
            entries = list(walk(json.loads(script.string or script.get_text())))
        except (json.JSONDecodeError, TypeError):
            continue
        for item in entries:
            locations = item.get("jobLocation", [])
            locations = locations if isinstance(locations, list) else [locations]
            names = []
            for loc in locations:
                if isinstance(loc, str):
                    names.append(loc)
                elif isinstance(loc, dict):
                    address = loc.get("address", {})
                    if isinstance(address, str):
                        names.append(address)
                    elif isinstance(address, dict):
                        names.append(", ".join(str(address[k]) for k in
                                              ("addressLocality", "addressRegion", "addressCountry")
                                              if address.get(k)))
            company = item.get("hiringOrganization", {})
            company = company.get("name", "") if isinstance(company, dict) else str(company)
            identifier = item.get("identifier", "")
            identifier = identifier.get("value", "") if isinstance(identifier, dict) else identifier
            try:
                result.append(Job(
                    source=source.name, external_id=str(identifier), title=plain(item["title"]),
                    company=company or source.company, location="; ".join(names) or source.location,
                    url=urljoin(page_url, item.get("url") or page_url),
                    description=plain(item.get("description", ""))[:60000],
                    published_at=date(item.get("datePosted")), expires_at=date(item.get("validThrough")),
                    employment=" ".join(item["employmentType"]) if isinstance(item.get("employmentType"), list)
                    else str(item.get("employmentType") or ""),
                    remote=item.get("jobLocationType") == "TELECOMMUTE",
                ))
            except (ValueError, KeyError, TypeError):
                continue
    if len(result) == 1:
        # A visible, explicitly labelled application link can point to the employer's hosted form.
        targets = {urljoin(page_url, a["href"]) for a in soup.select("a[href]")
                   if " ".join(a.stripped_strings).casefold() in
                   {"apply", "apply now", "apply for this job", "jetzt bewerben", "postuler"}}
        if len(targets) == 1:
            target = targets.pop()
            parts = urlsplit(target)
            direct_job = ((parts.hostname in {"job-boards.greenhouse.io", "job-boards.eu.greenhouse.io"}
                           and re.fullmatch(r"/[\w-]+/jobs/\d+/?", parts.path))
                          or (parts.hostname in {"jobs.lever.co", "jobs.eu.lever.co"}
                              and re.fullmatch(r"/[\w-]+/[0-9a-fA-F-]{36}(/apply)?/?", parts.path)))
            if direct_job and parts.scheme == "https" and not parts.username and not parts.password:
                result[0].apply_url = target
    return result


def rss_jobs(document: str, source: SourceConfig) -> list[Job]:
    if "<!DOCTYPE" in document.upper() or "<!ENTITY" in document.upper():
        raise ValueError("XML entity/doctype declarations are not accepted")
    root = ET.fromstring(document)
    jobs = []
    for entry in list(root.iter("item")) + list(root.iter("{http://www.w3.org/2005/Atom}entry")):
        values: dict[str, str] = {}
        link = ""
        for child in entry:
            name = child.tag.rsplit("}", 1)[-1]
            values[name] = child.text or ""
            if name == "link" and child.attrib.get("rel", "alternate") == "alternate":
                link = child.attrib.get("href", "") or child.text or ""
        if not link or not values.get("title"):
            continue
        try:
            jobs.append(Job(
                source=source.name, external_id=values.get("guid", values.get("id", link)),
                title=plain(values["title"]), company=source.company,
                location=values.get("location") or values.get("coverage") or source.location,
                url=urljoin(source.url, link),
                description=plain(values.get("description") or values.get("content") or
                                  values.get("summary", ""))[:60000],
                published_at=date(values.get("pubDate") or values.get("published")),
            ))
        except ValueError:
            continue
    return jobs


async def regional_feed(source: SourceConfig, fetcher: Fetcher) -> list[Job]:
    jobs = []
    cursor = ""
    for page in range(1, source.max_pages + 1):
        if source.kind == "arbeitnow":
            result = (await fetcher.get(f"https://www.arbeitnow.com/api/job-board-api?page={page}")).json()
            for item in result["data"]:
                jobs.append(Job(source=source.name, title=item["title"], company=item["company_name"],
                                location=item["location"], url=item["url"], remote=bool(item.get("remote")),
                                employment=" ".join(item.get("job_types") or []),
                                description=plain(item["description"])[:60000],
                                published_at=datetime.fromtimestamp(item["created_at"], timezone.utc)))
            if not result.get("links", {}).get("next"):
                break
        else:
            url = "https://himalayas.app/jobs/api?limit=20"
            result = (await fetcher.get(url + ("&cursor=" + quote(cursor, safe="") if cursor else ""))).json()
            for item in result["jobs"]:
                regions = item.get("locationRestrictions", [])
                location = ", ".join(regions) or ("Timezone restricted" if item.get("timezoneRestrictions")
                                                  else "Worldwide")
                jobs.append(Job(source=source.name, title=item["title"], company=item["companyName"],
                                location=location, url=item["guid"], apply_url=item.get("applicationLink") or "",
                                remote=True, employment=item.get("employmentType") or "",
                                description=plain(item["description"])[:60000],
                                published_at=datetime.fromtimestamp(item["pubDate"], timezone.utc),
                                expires_at=datetime.fromtimestamp(item["expiryDate"], timezone.utc)
                                if item.get("expiryDate") else None))
            cursor = result.get("nextCursor")
            if not cursor:
                break
    return jobs


async def fetch_source(source: SourceConfig, fetcher: Fetcher) -> list[Job]:
    if source.kind in {"arbeitnow", "himalayas"}:
        return await regional_feed(source, fetcher)
    if source.kind == "greenhouse":
        board = quote(source.board, safe="")
        response = await fetcher.get(f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs?content=true")
        return [Job(
            source=source.name, external_id=str(item["id"]), title=item["title"],
            company=source.company or source.board, location=item.get("location", {}).get("name", ""),
            url=item["absolute_url"], description=plain(item.get("content", ""))[:60000],
            # updated_at is not the original publication date.
        ) for item in response.json().get("jobs", [])]
    if source.kind == "lever":
        host = "api.eu.lever.co" if source.lever_region == "eu" else "api.lever.co"
        jobs = []
        for page in range(source.max_pages):
            response = await fetcher.get(
                f"https://{host}/v0/postings/{quote(source.board, safe='')}?mode=json&limit=100&skip={page * 100}"
            )
            items = response.json()
            if not isinstance(items, list):
                raise ValueError("Unexpected Lever feed shape")
            for item in items:
                description = item.get("descriptionPlain", "")
                for section in item.get("lists", []):
                    description += "\n" + section.get("text", "") + "\n" + plain(section.get("content", ""))
                description += "\n" + item.get("additionalPlain", "")
                jobs.append(Job(
                    source=source.name, external_id=item["id"], title=item["text"],
                    company=source.company or source.board,
                    location=item.get("categories", {}).get("location", ""),
                    url=item["hostedUrl"], apply_url=item.get("applyUrl", ""),
                    employment=item.get("categories", {}).get("commitment", ""),
                    workplace=item.get("workplaceType") or "",
                    description=description[:60000], remote=item.get("workplaceType") == "remote",
                ))
            if len(items) < 100:
                break
        return jobs
    response = await fetcher.get(source.url)
    if source.kind == "rss":
        return rss_jobs(response.text, source)
    jobs = jsonld_jobs(response.text, str(response.url), source)
    if source.link_selector:
        soup = BeautifulSoup(response.text, "html.parser")
        urls = dict.fromkeys(urljoin(str(response.url), a["href"])
                            for a in soup.select(source.link_selector) if a.get("href"))
        for url in list(urls)[:source.max_pages]:
            detail = await fetcher.get(url)
            jobs.extend(jsonld_jobs(detail.text, str(detail.url), source))
    return list({job.id: job for job in jobs}.values())

