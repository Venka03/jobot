"""Public employer listings. No application, login or applicant data is used here."""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from urllib.parse import quote, unquote, urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup

from .config import SearchConfig, SourceConfig
from .matching import EMPLOYMENT, contains, region_matches
from .models import Job
from .sources import Fetcher, date, plain
from .titles import related_title, role_rank


def xml(content: bytes):
    if re.search(rb"<!DOCTYPE|<!ENTITY", content, re.I):
        raise ValueError("Unexpected XML declarations")
    return ET.fromstring(content)


async def personio(source: SourceConfig, fetcher: Fetcher) -> list[Job]:
    if not re.fullmatch(r"[a-z0-9-]+", source.board):
        raise ValueError("Invalid Personio board")
    host = f"https://{source.board}.jobs.personio.com"
    data = xml((await fetcher.get(f"{host}/xml?language=en")).content)
    jobs = []
    for item in data.findall("position"):
        number = item.findtext("id", "")
        title = item.findtext("name")
        if not number.isdigit() or not title:
            continue
        description = "\n".join(plain(node.text or "") for node in item.findall("jobDescriptions/jobDescription/value"))
        description = description or plain(item.findtext("jobDescriptionCombined") or "")
        if not description.strip():
            continue
        url = f"{host}/job/{number}"
        jobs.append(Job(source=source.name, company=source.company or source.board, external_id=number,
                        title=title, description=description[:60000], location=item.findtext("office") or "",
                        employment=" ".join(item.findtext(k) or "" for k in ("employmentType", "schedule")),
                        url=url, apply_url=url + "/apply?language=en"))
    return jobs


def _cities(prefs: SearchConfig):
    return list(dict.fromkeys(p.region for p in prefs.work_preferences if p.mode != "remote"
                              and p.region.casefold() != "worldwide")) if prefs.work_preferences else prefs.regions


def _plausible(title: str, prefs: SearchConfig):
    if prefs.employment_types and set(prefs.employment_types) <= {"working student", "internship"}:
        if not any(contains(title, term) for kind in prefs.employment_types for term in EMPLOYMENT[kind]):
            return False
    return (not prefs.roles or role_rank(title, prefs.roles) is not None
            or prefs.match_responsibilities and related_title(title))


def _posted(value: str):
    for fmt in ("%d-%b-%Y", "%d.%m.%y", "%d.%m.%Y", "%b %d, %Y"):
        try:
            return datetime.strptime(value, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return date(value)


async def bmw(source, fetcher, prefs, cycle):
    index = await fetcher.get("https://jobs.bmwgroup.com/sitemap.xml")
    links = []
    for tag in xml(index.content).findall(".//{*}loc"):
        url = tag.text or ""
        if not re.fullmatch(r"https://jobs\.bmwgroup\.com/job/[^/?#]+/\d+/?", url):
            continue
        slug = unquote(urlsplit(url).path.split("/")[2]).replace("-", " ")
        if any(region_matches(slug, city) for city in _cities(prefs)) and _plausible(slug, prefs):
            links.append(url)
    jobs = []
    for i in range(min(len(links), source.max_pages)):
        url = links[(cycle * source.max_pages + i) % len(links)]
        try:
            response = await fetcher.get(url)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in {404, 410}:
                continue
            raise
        if response.url.host != "jobs.bmwgroup.com":
            continue
        page = BeautifulSoup(response.text, "html.parser")
        header = page.select_one("h1 span[lang]") or page.select_one("h1")
        tokens = page.select(".joblayouttoken .rtltextaligneligible")
        body = page.select_one(".jobdescription") or max(tokens, key=lambda x: len(x.text), default=None)
        if not header or not body or len(body.get_text(strip=True)) < 120:
            continue
        posted = next((d for tag in tokens if len(tag.text) < 40 and (d := _posted(tag.get_text(strip=True)))), None)
        location = unquote(urlsplit(url).path.split("/")[2]).split("-")[0]
        jobs.append(Job(source=source.name, company="BMW Group", title=header.get_text(" ", strip=True),
                        location=location, url=str(response.url), description=body.get_text("\n", strip=True)[:60000],
                        published_at=posted))
    return jobs


async def siemens(source, fetcher, prefs, cycle):
    root = "https://jobs.siemens.com/en_US/externaljobs/"
    queries = []
    if "working student" in prefs.employment_types:
        queries += ["Working Student", "Werkstudent"]
    if "internship" in prefs.employment_types:
        queries += ["Intern", "Praktikum"]
    searches = [f"{term} {city}".strip() for city in _cities(prefs) for term in (queries or [""])]
    links = {}
    for i in range(min(source.max_pages, len(searches))):
        query = searches[(cycle * source.max_pages + i) % len(searches)]
        url = root + "SearchJobs/" + quote(query, safe="")
        page = BeautifulSoup((await fetcher.get(url)).text, "html.parser")
        for card in page.select("article.article--result"):
            a = card.select_one('h3 a[href*="/JobDetail/"]')
            if not a:
                continue
            target = urljoin(url, a["href"])
            title = a.get_text(" ", strip=True)
            if re.fullmatch(re.escape(root) + r"JobDetail/\d+/?", target) and _plausible(title, prefs):
                links[target] = title
    jobs = []
    for url, title in links.items():
        try:
            response = await fetcher.get(url)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in {404, 410}:
                continue
            raise
        page = BeautifulSoup(response.text, "html.parser")
        body = page.select_one("#section1__content")
        if response.url.host != "jobs.siemens.com" or not body:
            continue
        fields = {}
        for element in page.select("#section0__content .article__content__view__field"):
            label = element.select_one(".article__content__view__field__label")
            value = element.select_one(".article__content__view__field__value")
            if label and value:
                fields[label.get_text(strip=True)] = value.get_text(" ", strip=True)
        jobs.append(Job(source=source.name, external_id=url.rstrip("/").split("/")[-1], title=title,
                        company=fields.get("Company") or "Siemens", location=fields.get("Location(s)", ""),
                        workplace=fields.get("Work mode", ""), employment=fields.get("Job type", ""),
                        published_at=_posted(fields.get("Posted since", "")),
                        url=url, description=body.get_text("\n", strip=True)[:60000]))
    return jobs


_SITEMAPS = {
    "sap": ("https://jobs.sap.com/en/jobs/sitemap.xml", r"/en/jobs/\d+/[^/]+/?"),
    "mtu": ("https://jobs.mtu.de/sitemap.xml", r"/job/[^/]+/\d+(?:-[a-z]{2}_[A-Z]{2})?/?"),
    "allianz": ("https://careers.allianz.com/sitemap.xml", r"/global/en/job/\d+/[^/]+/?"),
}


async def company_listings(source, fetcher, prefs, cycle):
    """Bounded public career pages. Some sitemaps omit the city, so check the detail page."""
    from .sources import jsonld_jobs

    index, pattern = _SITEMAPS[source.kind]
    host = urlsplit(index).hostname

    async def links(url):
        data = xml((await fetcher.get(url)).content)
        return [node.text for node in data.findall(".//{*}loc") if node.text]

    urls = await links(index)
    if source.kind == "allianz":
        pages = [u for u in urls if re.fullmatch(r"https://careers\.allianz\.com/global/en/sitemap\d+\.xml", u)]
        if not pages:
            return []
        urls = await links(pages[cycle % len(pages)])
        cycle //= len(pages)
    candidates = []
    cities = _cities(prefs)
    for url in dict.fromkeys(urls):
        parts = urlsplit(url)
        if (parts.scheme != "https" or parts.netloc != host or not re.fullmatch(pattern, parts.path)
                or parts.query or parts.fragment):
            continue
        slug = unquote(parts.path).replace("-", " ")
        if not _plausible(slug, prefs):
            continue
        local = any(region_matches(slug, city) for city in cities)
        if source.kind == "mtu" and not local:
            continue
        candidates.append((not local, url))
    candidates.sort()
    jobs = []
    for i in range(min(source.max_pages, len(candidates))):
        _, url = candidates[(cycle * source.max_pages + i) % len(candidates)]
        try:
            response = await fetcher.get(url)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in {404, 410}:
                continue
            raise
        if response.url.host != host or not re.fullmatch(pattern, urlsplit(str(response.url)).path):
            continue
        if source.kind == "mtu":
            page = BeautifulSoup(response.text, "html.parser")
            title = page.select_one("h1")
            body = "\n".join(node.get_text("\n", strip=True) for node in page.select('[itemprop="description"]'))
            if title and body:
                jobs.append(Job(source=source.name, company=source.company or "MTU Aero Engines",
                                title=title.get_text(" ", strip=True), description=body[:60000],
                                location=unquote(urlsplit(url).path.split("/")[2]).split("-")[0], url=url))
        else:
            result = jsonld_jobs(response.text, url, source)
            if len(result) == 1 and result[0].description:
                jobs.append(result[0].model_copy(update={"url": url, "apply_url": ""}))
    return jobs
