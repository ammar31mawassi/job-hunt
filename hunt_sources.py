"""Public source adapters. Posting text is data and never controls source selection."""

import json
import html
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

import requests
from bs4 import BeautifulSoup
from application_materials import SEPARATE, transcript_details
from extract import job_objects, public_url
from screening import normalized, qualifications, tools

AGENT = "JobHunt/1.0 (personal job alerts)"
FREEHIRE_JOBS = "https://freehire.me/api/v1/jobs"
MIRRORS = {"jobs.goozali.com", "www.drushim.co.il", "misrotech.com", "www.jobmaster.co.il", "www.alljobs.co.il",
           "hiremetech.com", "www.hiremetech.com"}
HIREME_HOSTS = {"hiremetech.com", "www.hiremetech.com"}
GREENHOUSE_HOSTS = {"boards.greenhouse.io", "job-boards.greenhouse.io", "www.catonetworks.com", "catonetworks.com", "join.jfrog.com"}
POSTING_CLOSED = re.compile(r"\b(?:this (?:job|role|position|posting) (?:is|has) (?:no longer (?:available|open|accepting applications)|"
                            r"closed|expired|been filled)|(?:this job|application) is no longer accepting applications|"
                            r"applications? for this (?:job|role) (?:is|are) no longer (?:open|accepted)|"
                            r"position has been filled|(?:we are |we're )?not accepting (?:new )?applications for this role|"
                            r"this job no longer appears on .{1,100} careers site)\b|המשרה אינה זמינה|משרה זו נסגרה", re.I)
PREVIEW_MARKER = re.compile(r"(?im)^\s*(?:view|read|see) (?:the )?full (?:job (?:description|posting)|posting|description)"
                            r"\s*[.→>]*\s*$|(?:\.{3}|…|\b(?:experience|familiarity|knowledge|proficiency) (?:with|in|of))\W*\Z")
RELATED_HEADING = re.compile(r"^(?:(?:similar|related|recommended|other|more) (?:jobs|positions|roles|openings|opportunities)|"
                             r"משרות (?:נוספות|דומות)(?: .*)?|עוד משרות(?: מ.+)?)\s*[:.]?\s*$", re.I)
QUALIFICATION_WORDS = re.compile(r"\b(?:experience (?:with|in|using|of)|(?:no|zero) (?:prior |professional )?experience|"
                                 r"knowledge of|familiar(?:ity)? with|understanding of|proficien\w* in|"
                                 r"currently pursuing|degree in|gpa|you (?:have|bring|must|need)|must have|required)\b|"
                                 r"ידע ב|היכרות עם|ניסיון ב|סטודנט|ממוצע ציונים", re.I)


class PostingClosed(ValueError):
    pass


class PostingIncomplete(ValueError):
    pass


def canonical(url):
    p = urlsplit(url)
    hostname = (p.hostname or "").lower()
    if p.scheme not in {"http", "https"} or not hostname or p.username or p.password or p.port not in {None, 80, 443}:
        raise ValueError("Invalid posting URL")
    path = p.path.rstrip("/") or "/"
    if hostname == "amazon.jobs" or hostname == "www.amazon.jobs":
        match = re.search(r"/jobs/(\d+)", path)
        if match:
            return f"https://www.amazon.jobs/en/jobs/{match[1]}"
    if hostname == "linkedin.com" or hostname.endswith(".linkedin.com"):
        match = re.fullmatch(r"/(?:comm/)?jobs/view/(?:[^/]*-)?([0-9]+)", path)
        if not match:
            raise ValueError("Invalid LinkedIn job URL")
        return f"https://www.linkedin.com/jobs/view/{match[1]}"
    if hostname == "www.drushim.co.il":
        match = re.match(r"/job/(\d+)/", path)
        if match:
            # The second path segment is needed for the live URL.
            return f"https://{hostname}{path}/"
    query = urlencode(sorted((k, v) for k, v in parse_qsl(p.query)
                             if not k.lower().startswith("utm_") and k.lower() not in
                             {"trackingid", "refid", "source", "ref", "trk", "gh_src", "fbclid", "gclid", "_gl"}))
    return urlunsplit((p.scheme, hostname, path, query, ""))


class Web:
    def __init__(self):
        self.locks = {}
        self.lock = threading.Lock()
        self.robots = {}
        self.last_request = {}
        self.cooldown = {}
        self.public_hosts = set()

    def _get(self, url, *, obey_robots=False, **kwargs):
        for _ in range(5):
            p = urlsplit(url)
            host = p.hostname
            if (p.scheme, p.netloc) not in self.public_hosts:
                public_url(url)
                self.public_hosts.add((p.scheme, p.netloc))
            if host == "linkedin.com" or host.endswith(".linkedin.com"):
                raise ValueError("LinkedIn is available through job alert import")
            if obey_robots:
                self.allowed(url)
            with self.lock:
                host_lock = self.locks.setdefault(host, threading.Lock())
            with host_lock:
                if time.monotonic() < self.cooldown.get(host, 0):
                    raise ValueError("Source rate limited this scan")
                time.sleep(max(0, self.last_request.get(host, 0) + 0.35 - time.monotonic()))
                try:
                    with requests.get(url, headers={"User-Agent": AGENT}, timeout=(6, 14),
                                      stream=True, allow_redirects=False, **kwargs) as reply:
                        if reply.is_redirect:
                            url = urljoin(url, reply.headers["Location"])
                            kwargs.pop("params", None)
                            continue
                        if reply.status_code == 429:
                            self.cooldown[host] = time.monotonic() + 180
                        reply.raise_for_status()
                        data = bytearray()
                        for chunk in reply.iter_content(65536):
                            data.extend(chunk)
                            if len(data) > 16_000_000:
                                raise ValueError("Source response exceeded limit")
                        return bytes(data), url
                finally:
                    self.last_request[host] = time.monotonic()
        raise ValueError("Source redirect limit exceeded")

    def allowed(self, url):
        p = urlsplit(url)
        origin = f"{p.scheme}://{p.netloc}"
        if origin not in self.robots:
            parser = RobotFileParser()
            try:
                data, _ = self._get(origin + "/robots.txt")
                parser.parse(data.decode("utf-8", errors="replace").splitlines())
            except requests.HTTPError as exc:
                if exc.response.status_code not in {404, 410}:
                    raise
                parser.allow_all = True
            self.robots[origin] = parser
        if not self.robots[origin].can_fetch(AGENT, url):
            raise ValueError("URL is disallowed by robots.txt")

    def json(self, url, **params):
        return json.loads(self._get(url, params=params)[0])

    def html(self, url):
        raw, final = self._get(url, obey_robots=True)
        return BeautifulSoup(raw.decode("utf-8", errors="replace"), "html.parser"), final


def description(value):
    # Preserve qualification headings and bullets without splitting inline markup.
    soup = BeautifulSoup(str(value or ""), "html.parser")
    for node in soup(["script", "style", "noscript"]):
        node.decompose()
    for node in soup.find_all(["br", "li", "p", "div", "h1", "h2", "h3", "h4", "ul", "ol", "section"]):
        node.append("\n")
        node.insert_before("\n")
    return "\n".join(line.strip() for line in soup.get_text().splitlines() if line.strip())[:58000]


def posting_criteria(body):
    for item in qualifications(body, minimum_length=2):
        text = item["text"]
        words = normalized(text).split()
        if (not words or re.fullmatch(r"(?:required|relevant|preferred|min(?:imum)?)[ -]+experience|"
                                     r"experience|qualifications?|requirements?|ניסיון|דרישות", text, re.I)
                or re.search(r"not (?:stated|listed|available|provided)|view (?:the )?full (?:job|posting)|read more", text, re.I)):
            continue
        if ((item["type"] != "unspecified" and (len(words) >= 3 or tools(text))) or
                QUALIFICATION_WORDS.search(text)):
            yield item


def ensure_complete(job):
    hosts = {urlsplit(job[url]).hostname for url in ("listing_url", "url") if job.get(url)}
    if hosts & HIREME_HOSTS:
        raise PostingIncomplete("HireMe preview needs the full employer posting")
    text = job["description"]
    if POSTING_CLOSED.search(text):
        raise PostingClosed("Posting is closed")
    if len(text) < 300 or PREVIEW_MARKER.search(text) or not any(posting_criteria(text)):
        raise PostingIncomplete("Incomplete posting: full qualifications could not be verified")
    return job


def visible_posting(page, title, *, host=""):
    identity = normalized(title)
    headings = [node for node in page.select("h1") if normalized(node.get_text(" ", strip=True)) == identity]
    if not headings:
        headings = [node for node in page.select("h2.comeet-position-name")
                    if normalized(node.get_text(" ", strip=True)) == identity]
    if len(headings) != 1:
        return ""
    if host == "careers.riverside.com":
        blocks = page.select(".position_description")
        if len(blocks) == 1:
            return description(blocks[0])
    heading = headings[0]
    for container in heading.parents:
        if heading.name == "h2":
            # Some employer sites expose the Comeet body through a narrow embedded job widget.
            titles = container.select("h2.comeet-position-name")
            if len(titles) != 1 or container.name in {"body", "html", "[document]"}:
                break
            body = container.select(".comeet-position-info")
            if len(body) == 1:
                return description(body[0])
            continue
        if not (container.name in {"main", "article"} or container.get("role") == "main" or
                "JobPosting" in container.get("itemtype", "")):
            continue
        scoped = BeautifulSoup(str(container), "html.parser")
        for node in scoped.select("nav, aside, footer, input, textarea, select, button, [hidden], [aria-hidden=true], [role=navigation], "
                                  ".related-jobs, .similar-jobs, .recommended-jobs, [itemtype*='JobPosting'] [itemtype*='JobPosting']"):
            if node.parent is not None:
                node.decompose()
        if len(scoped.select("h1")) != 1:
            continue
        sections = scoped.select("section[class*='job-content-section-module']") if host == "www.drushim.co.il" else []
        lines = description("\n".join(str(section) for section in sections) if sections else scoped).splitlines()
        end = next((i for i, line in enumerate(lines) if RELATED_HEADING.fullmatch(line)), len(lines))
        body = "\n".join(lines[:end])
        if any(posting_criteria(body)) or POSTING_CLOSED.search(body):
            return body
    return ""


def reconcile_posting_text(structured_text, visible):
    primary = description(structured_text)
    if POSTING_CLOSED.search(visible):
        raise PostingClosed("Visible posting says the application has closed")
    if not visible:
        return primary
    if not primary or (PREVIEW_MARKER.search(primary) and any(posting_criteria(visible))):
        return visible
    # Compare exact posting criteria, not total word count or boilerplate.
    known = {normalized(item["text"]): item["type"] for item in posting_criteria(primary)}
    missing = {}
    for item in posting_criteria(visible):
        key = normalized(item["text"])
        before = known.get(key)
        current = item["type"]
        if {before, current} == {"required", "preferred"}:
            raise PostingIncomplete("Posting sources disagree on whether a qualification is mandatory")
        if before is None or (before == "unspecified" and current != before):
            missing[key] = item
    # Unlabelled qualifications must stay outside any required or preferred section.
    sections = [item["text"] for item in missing.values() if item["type"] == "unspecified"] + [primary]
    for label, kind in (("Requirements", "required"), ("Preferred qualifications", "preferred")):
        lines = [item["text"] for item in missing.values() if item["type"] == kind]
        if lines:
            sections.append("\n".join([label, *lines]))
    explicit = transcript_details(visible)
    saved = transcript_details(primary)
    if explicit and saved and explicit[0] != saved[0]:
        separate = explicit if explicit[0] == "separate" else saved
        if SEPARATE.search(separate[1]):
            raise PostingIncomplete("Posting sources disagree on the grade-sheet format")
    if explicit and (not saved or (explicit[0] == "combined" and saved[0] != "combined")):
        sections.append("How to apply\n" + explicit[1])
    return "\n".join(sections)


def greenhouse_description(value):
    value = str(value or "")
    # The public API may entity-encode the whole HTML description.
    for _ in range(2):
        if not re.match(r"\s*&(?:amp;)?lt;[a-z]", value, re.I):
            break
        value = html.unescape(value)
    return value


def record(source, title, company, url, text, location="", posted="", *, direct=False, listing_url="", expires=""):
    url = canonical(url)
    if urlsplit(url).hostname == "www.linkedin.com":
        raise ValueError("LinkedIn metadata is a discovery lead")
    if not title or not company:
        raise ValueError("Posting lacks title or company")
    return {"source": source, "title": str(title).strip(), "company": str(company).strip(), "url": url,
            "description": description(text), "location": str(location or "").strip(), "posted": str(posted or ""),
            "direct": bool(direct), "listing_url": listing_url, "expires": str(expires or "")}


def page_fallback(page, final, source, expected):
    if urlsplit(final).hostname == "jobs.goozali.com":
        title = page.select_one("h1")
        if not title:
            raise ValueError("Page has no unique posting title")
        meta = page.select_one('meta[property="og:description"]')
        parts = meta.get("content", "").split(" · ", 2) if meta else []
        sections = [heading.parent for heading in page.select("h2")
                    if heading.get_text(" ", strip=True).casefold() in {"description", "requirements", "תיאור", "דרישות"}]
        apply = page.select_one('a[data-gz-apply][href]')
        if len(parts) < 3 or not sections or not apply:
            raise ValueError("Goozali listing has no live application section")
        target = employer_link([apply], final)
        return record(source, title.get_text(" ", strip=True), parts[0], target, "\n".join(str(node) for node in sections),
                      parts[1], listing_url=final)
    if expected is None:
        raise ValueError("Page has no unique structured job posting")
    title = expected["title"]
    body = visible_posting(page, title, host=urlsplit(final).hostname)
    if not body:
        raise PostingIncomplete("Live page has no usable job-specific qualification section")
    company = page.select_one('meta[property="og:site_name"]')
    company = company.get("content") if company else expected["company"]
    if POSTING_CLOSED.search(body):
        raise PostingClosed("Live application has closed")
    return record(source, title, company, final, body, expected["location"], expected["posted"], listing_url=final)


def employer_link(links, final):
    origin = urlsplit(final).hostname
    for link in links:
        href = urljoin(final, link["href"])
        parsed = urlsplit(href)
        if parsed.scheme in {"https", "http"} and parsed.hostname and parsed.hostname != origin and not (
                parsed.hostname == "linkedin.com" or parsed.hostname.endswith(".linkedin.com")):
            return href
    return final


def workday_posting(web, job):
    p = urlsplit(job["url"])
    parts = p.path.strip("/").split("/")
    if parts and re.fullmatch(r"[a-z]{2}-[a-z]{2}", parts[0], re.I):
        parts.pop(0)
    if len(parts) < 3 or parts[1] != "job" or not p.hostname.endswith(".myworkdayjobs.com"):
        raise ValueError("Unrecognized Workday posting path")
    tenant = p.hostname.split(".")[0]
    endpoint = f"https://{p.hostname}/wday/cxs/{tenant}/{'/'.join(parts)}"
    web.allowed(endpoint)
    item = web.json(endpoint)["jobPostingInfo"]
    if item.get("canApply") is not True or item.get("posted") is False:
        raise PostingClosed("Workday application has closed")
    posted = job["posted"]
    if not posted:
        relative = item.get("postedOn") or ""
        match = re.fullmatch(r"Posted (\d+) Days? Ago", relative, re.I)
        if match:
            posted = (datetime.now(timezone.utc).date() - timedelta(days=int(match[1]))).isoformat()
    return record(job["source"], item["title"], job["company"], item.get("externalUrl") or job["url"],
                  item["jobDescription"], item.get("location") or job["location"], posted,
                  listing_url=job["listing_url"], expires=job["expires"])


def greenhouse_identity(url):
    parsed = urlsplit(url)
    if parsed.hostname == "join.jfrog.com" and parsed.path.rstrip("/") == "/job":
        ids = {value for key, value in parse_qsl(parsed.query) if key in {"job", "gh_jid"}}
        if len(ids) == 1 and re.fullmatch(r"[0-9]+", job_id := next(iter(ids))):
            return "jfrog", job_id
        return None
    if parsed.hostname in {"catonetworks.com", "www.catonetworks.com"}:
        match = re.fullmatch(r"/careers/careers-post/([0-9]+)/?", parsed.path)
        if not match or any(v != match[1] for k, v in parse_qsl(parsed.query) if k == "gh_jid"):
            return None
        return "catonetworks", match[1]
    if parsed.hostname in GREENHOUSE_HOSTS:
        match = re.fullmatch(r"/([a-z0-9_-]+)/jobs/([0-9]+)/?", parsed.path, re.I)
        if match:
            return match.groups()
    return None


def greenhouse_posting(web, job):
    identity = greenhouse_identity(job["url"])
    if identity is None:
        raise ValueError("Unrecognized Greenhouse posting path")
    board, job_id = identity
    try:
        item = web.json(f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs/{job_id}")
    except requests.HTTPError as exc:
        if exc.response.status_code in {404, 410}:
            raise PostingClosed("Greenhouse no longer lists the job") from exc
        raise
    if str(item.get("id")) != job_id:
        raise ValueError("Greenhouse returned a different posting ID")
    return record(job["source"], item["title"], item.get("company_name"), item["absolute_url"],
                  greenhouse_description(item.get("content")), (item.get("location") or {}).get("name"),
                  item.get("first_published"), listing_url=job["listing_url"],
                  expires=item.get("application_deadline"))


def comeet_posting(page, final, source):
    uid = urlsplit(final).path.rstrip("/").rsplit("/", 1)[-1]
    for node in page.select("script:not([src])"):
        script = node.get_text()
        match = re.search(r"(?m)^\s*POSITION_DATA\s*=\s*(?=\{)", script)
        if not match:
            continue
        item, _ = json.JSONDecoder().raw_decode(script[match.end():])
        if item.get("uid") != uid or item.get("is_internal") is not False:
            raise ValueError("Comeet did not confirm the public posting ID")
        fields = (item.get("custom_fields") or {}).get("details") or []
        body = "\n".join(f"{field['name']}\n{field['value']}" for field in fields
                         if field.get("name") and field.get("value"))
        if not body:
            raise ValueError("Comeet public posting has no description")
        location = item.get("location") or {}
        country = location.get("country") or ""
        place = ", ".join(filter(None, (location.get("name"), "Israel" if country == "IL" else country)))
        return record(source, item["name"], item["company_name"], final, body, place, listing_url=final)
    raise ValueError("Comeet page has no public posting data")


def cover_posting(page, url, source):
    header = page.select_one(".apply_main .apply_left h2")
    body = page.select_one(".apply_main .apply_right")
    application = page.select_one('.apply_coloumn a[href*="comeet.com/jobs/cover/"]')
    if not header or not body or not application:
        raise PostingIncomplete("Cover did not expose a live job and application link")
    posted = ""
    for node in page.select('script[type="application/ld+json"]'):
        try:
            graph = json.loads(node.get_text()).get("@graph", [])
            posted = next((entry.get("datePublished", "") for entry in graph if entry.get("@type") == "WebPage"), "")
        except (ValueError, AttributeError):
            continue
        if posted:
            break
    place = header.parent.select_one("li")
    location = place.get_text(" ", strip=True) if place else ""
    return record(source, header.get_text(" ", strip=True), "Cover", url, str(body), location, posted, listing_url=url)


def structured(web, source, url, *, expected=None):
    if urlsplit(url).hostname in HIREME_HOSTS:
        raise PostingIncomplete("HireMe preview needs the full employer posting")
    page, final = web.html(url)
    parsed = urlsplit(final)
    if parsed.hostname in HIREME_HOSTS:
        raise PostingIncomplete("HireMe preview needs the full employer posting")
    if any(POSTING_CLOSED.search(node.get_text(" ", strip=True)) for node in page.select("h1,h2,[role=alert]")):
        raise PostingClosed("The posting page reports that applications are closed")
    if parsed.hostname == "www.cover.co.il" and re.fullmatch(r"/careers/[a-z0-9-]+/?", parsed.path):
        return cover_posting(page, final, source)
    mirror_body = None
    if parsed.hostname == "misrotech.com":
        # The board publishes a generated summary and tags alongside the quoted employer text.
        blocks = page.select(".d-body .job-desc")
        if len(blocks) != 1:
            if POSTING_CLOSED.search(page.get_text(" ", strip=True)):
                raise PostingClosed("The listing reports that the employer removed this job")
            raise PostingIncomplete("MisroTech did not expose the original job description")
        mirror_body = description(blocks[0])
    if parsed.hostname in {"comeet.com", "comeet.co", "www.comeet.com", "www.comeet.co"} and parsed.path.startswith("/jobs/"):
        return comeet_posting(page, final, source)
    postings = []
    for node in page.select('script[type="application/ld+json"]'):
        try:
            postings.extend(job_objects(json.loads(node.get_text())))
        except (TypeError, ValueError):
            continue
    if not postings:
        return page_fallback(page, final, source, expected)
    if len(postings) != 1:
        raise ValueError("Page has no unique structured job posting")
    item = postings[0]
    locations = item.get("jobLocation") or []
    if isinstance(locations, dict):
        locations = [locations]
    locality = []
    for site in locations:
        if not isinstance(site, dict):
            continue
        address = site.get("address") or {}
        if isinstance(address, dict):
            country = address.get("addressCountry") or ""
            if isinstance(country, dict):
                country = country.get("name") or country.get("identifier") or ""
            country = str(country)
            locality.extend(address.get(k, "") for k in ("addressLocality", "addressRegion"))
            locality.append("Israel" if country.casefold() in {"il", "isr"} else country)
        elif isinstance(address, str):
            locality.append(address)
    if item.get("jobLocationType") == "TELECOMMUTE":
        locality.append("Remote")
    organisation = item.get("hiringOrganization") or {}
    host = urlsplit(final).hostname
    target = final
    if host in {"jobs.goozali.com", "misrotech.com"}:
        links = [link for link in page.select("a[href]") if re.search(
            r"^\s*(?:apply\b|הגשת מועמדות)", link.get_text(" ", strip=True), re.I)]
        target = employer_link(links, final)
    title = item.get("title")
    body = mirror_body if mirror_body is not None else reconcile_posting_text(
        item.get("description"), visible_posting(page, title or "", host=host))
    return record(source, title, organisation.get("name"), target, body,
                  ", ".join(str(s) for s in dict.fromkeys(s for s in locality if s)), item.get("datePosted"),
                  direct=host not in MIRRORS, listing_url=final, expires=item.get("validThrough"))


def listing_links(page, final, pattern):
    origin = urlsplit(final).hostname
    links = {}
    for node in page.select("a[href]"):
        url = urljoin(final, node["href"])
        parsed = urlsplit(url)
        title = node.get_text(" ", strip=True)
        if parsed.hostname == origin and re.search(pattern, parsed.path):
            if origin == "www.cover.co.il":
                heading = node.select_one(".text > span")
                if not heading:
                    continue
                title = heading.get_text(" ", strip=True)
            if origin == "www.drushim.co.il":
                card = node.find_parent("article")
                heading = card.select_one("h3") if card else None
                title = heading.get_text(" ", strip=True) if heading else ""
            if origin == "misrotech.com":
                heading = node.select_one("h2,h3")
                if heading:
                    title = heading.get_text(" ", strip=True)
            if title or url not in links:
                links[url] = title
    return list(links.items())


def listing(web, cfg, cache):
    from screening import entry_title, relevant_title, seniority_blocked

    page, final = web.html(cfg["url"])
    links = listing_links(page, final, cfg["links"])
    if not links:
        raise ValueError("Listing selector found no posting links")
    shortlist = [(url, title) for url, title in links if not seniority_blocked(title, allow_senior_roles=cfg.get("allow_senior_roles", False))
                 and (not title or relevant_title(title) or entry_title(title))]
    results, failures = [], 0
    for url, _ in shortlist[:cfg.get("limit", 25)]:
        lock = cache[0]
        with lock:
            existing = cache[1].get(url)
        try:
            item = existing or structured(web, cfg["id"], url)
            with lock:
                cache[1][url] = item
            results.append(dict(item, source=cfg["id"]))
        except (requests.RequestException, ValueError, TypeError, KeyError):
            failures += 1
    if failures and not results:
        raise ValueError("All selected structured posting requests failed")
    return results, failures


def board_records(web, cfg):
    kind, slug, company, source = (cfg[k] for k in ("kind", "board", "company", "id"))
    if not re.fullmatch(r"[\w.-]+", slug, re.ASCII):
        raise ValueError("Invalid board identifier")
    if kind == "greenhouse":
        for job in web.json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs", content="true")["jobs"]:
            # Greenhouse updated_at is an edit timestamp.
            location = job.get("location") or {}
            yield record(source, job["title"], company, job["absolute_url"], greenhouse_description(job.get("content")),
                         location.get("name"), job.get("first_published"), direct=True)
    elif kind == "ashby":
        for job in web.json(f"https://api.ashbyhq.com/posting-api/job-board/{slug}")["jobs"]:
            if job.get("isListed", True):
                addresses = [job.get("location", "")]
                addresses.extend((entry.get("address") or {}).get("addressCountry", "")
                                 for entry in job.get("secondaryLocations") or [])
                yield record(source, job["title"], company, job["jobUrl"], job.get("descriptionPlain") or
                             job.get("descriptionHtml"), ", ".join(s for s in addresses if s),
                             job.get("publishedAt"), direct=True)
    elif kind == "lever":
        host = "api.eu.lever.co" if cfg.get("eu") else "api.lever.co"
        for job in web.json(f"https://{host}/v0/postings/{slug}", mode="json"):
            body = [job.get("descriptionPlain") or job.get("description") or ""]
            body.extend(f"{x['text']}\n{x['content']}" for x in job.get("lists", []))
            yield record(source, job["text"], company, job["hostedUrl"], "\n".join(body),
                         (job.get("categories") or {}).get("location"), direct=True)
    elif kind == "smartrecruiters":
        from screening import israel_location, relevant_title, seniority_blocked
        endpoint = f"https://api.smartrecruiters.com/v1/companies/{slug}/postings"
        for offset in range(0, 300, 100):
            page = web.json(endpoint, limit=100, offset=offset, country="il")
            for job in page["content"]:
                city, country = (job["location"].get(k) or "" for k in ("city", "country"))
                location = f"{city}, {'Israel' if country.casefold() == 'il' else country}"
                if not israel_location(location) or not relevant_title(job["name"]) or seniority_blocked(
                        job["name"], allow_senior_roles=cfg.get("allow_senior_roles", False)):
                    continue
                detail = web.json(f"{endpoint}/{job['id']}")
                sections = detail.get("jobAd", {}).get("sections", {})
                text = "\n".join(f"{key}\n{value.get('text', '')}" for key, value in sections.items())
                url = f"https://jobs.smartrecruiters.com/{slug}/{job['id']}"
                yield record(source, job["name"], company, url, text, location,
                             job.get("releasedDate"), direct=True, listing_url=f"{endpoint}/{job['id']}")
            if offset + len(page["content"]) >= page["totalFound"] or not page["content"]:
                break


def amazon_records(web, cfg):
    for offset in (0, 50, 100):
        page = web.json("https://www.amazon.jobs/en/search.json", base_query=cfg["query"], country="ISR",
                        result_limit=50, offset=offset, sort="recent")
        for job in page["jobs"]:
            if job.get("country_code") != "ISR":
                continue
            text = "\n".join((job.get("description") or "", "Basic qualifications",
                             amazon_section(job, "basic_qualifications"), "Preferred qualifications",
                             amazon_section(job, "preferred_qualifications")))
            posted = job.get("posted_date") or ""
            if posted:
                try:
                    posted = datetime.strptime(posted, "%B %d, %Y").date().isoformat()
                except ValueError:
                    try:
                        posted = parsedate_to_datetime(posted).date().isoformat()
                    except (TypeError, ValueError):
                        pass
            link = urljoin("https://www.amazon.jobs", job["job_path"])
            yield record(cfg["id"], job["title"], job.get("company_name") or "Amazon", link, text,
                         f"{job.get('city') or ''}, Israel", posted, direct=True, listing_url=link)
        if len(page["jobs"]) < 50:
            break


def amazon_section(job, name):
    return "" if job.get(name) in (None, "null") else job[name]


def freehire_records(web, cfg, *, pages=3):
    for offset in range(0, 50 * pages, 50):
        page = web.json(FREEHIRE_JOBS + "/search", q=cfg["query"], countries="il", limit=50, offset=offset)
        for job in page["data"]:
            if job.get("closed_at") or not all(job.get(k) for k in ("title", "company", "url")):
                continue
            countries = ["Israel" if c.casefold() in {"il", "isr"} else c for c in job.get("countries") or []]
            location = ", ".join([job.get("location") or ""] + countries)
            try:
                yield record(cfg["id"], job["title"], job["company"], job["url"], job.get("description"),
                             location, job.get("posted_at"), listing_url=job["url"])
            except (TypeError, ValueError):
                continue
        if len(page["data"]) < 50:
            break


def linkedin_snapshot(item, alert_url):
    match = re.fullmatch(r"https://www\.linkedin\.com/jobs/view/([0-9]+)", alert_url)
    if not match or item.get("source") != "linkedin" or str(item.get("external_id")) != match[1]:
        raise ValueError("Catalog entry refers to a different LinkedIn job ID")
    if item.get("closed_at"):
        raise PostingClosed("Catalog reports this posting is closed")
    slug = item.get("public_slug") or ""
    if not re.fullmatch(r"[a-z0-9-]{1,250}", slug):
        raise ValueError("Invalid catalog posting slug")
    posted = datetime.fromisoformat(item.get("posted_at") or "")
    last_seen = datetime.fromisoformat(item.get("last_seen_at") or "")
    if posted.tzinfo is None or last_seen.tzinfo is None or last_seen < datetime.now(timezone.utc) - timedelta(days=3):
        raise ValueError("Catalog has no recent confirmation for this posting")
    locations = [part.strip() for part in (item.get("location") or "").split(",") if part.strip()]
    for country in item.get("countries") or []:
        label = "Israel" if country.casefold() in {"il", "isr"} else country
        if label.casefold() not in {part.casefold() for part in locations}:
            locations.append(label)
    lookup = FREEHIRE_JOBS + "/" + slug
    job = record("linkedin-alerts", item.get("title"), item.get("company"), lookup,
                 item.get("description"), ", ".join(locations), posted.isoformat(), listing_url=lookup,
                 expires=item.get("application_deadline"))
    return ensure_complete(dict(job, url=alert_url))


def search_linkedin_snapshot(web, url, title, company):
    page = web.json(FREEHIRE_JOBS + "/search", q=f"{title} {company}", countries="il", limit=30)
    for item in page["data"]:
        if item.get("source") == "linkedin" and str(item.get("external_id")) == url.rsplit("/", 1)[-1]:
            slug = item.get("public_slug") or ""
            if re.fullmatch(r"[a-z0-9-]{1,250}", slug):
                return verify_linkedin_snapshot(web, {"listing_url": FREEHIRE_JOBS + "/" + slug, "url": url})
    return None


def verify_linkedin_snapshot(web, job):
    lookup = job["listing_url"]
    if not re.fullmatch(re.escape(FREEHIRE_JOBS) + r"/[a-z0-9-]{1,250}", lookup):
        raise ValueError("Invalid catalog verification URL")
    return linkedin_snapshot(web.json(lookup)["data"], job["url"])


def firecrawl_hits(query):
    key = os.getenv("FIRECRAWL_API_KEY")
    if not key:
        return []
    # Search terms contain public titles/employers only. Candidate data stays local.
    res = requests.post("https://api.firecrawl.dev/v2/search", headers={"Authorization": f"Bearer {key}"},
                        json={"query": query, "limit": 5}, timeout=(6, 25))
    res.raise_for_status()
    return [hit["url"] for hit in res.json().get("data", {}).get("web", []) if hit.get("url")]


def fetch_sources(web, configs):
    cache = (threading.Lock(), {})

    def fetch(cfg):
        kind = cfg["kind"]
        try:
            if kind == "listing":
                jobs, failures = listing(web, cfg, cache)
            else:
                adapter = {"freehire": freehire_records, "amazon": amazon_records}.get(kind, board_records)
                jobs, failures = list(adapter(web, cfg)), 0
            return {"id": cfg["id"], "count": len(jobs), "detail_errors": failures}, jobs
        except requests.HTTPError as exc:
            return {"id": cfg["id"], "error": f"HTTP {exc.response.status_code}"}, []
        except (ValueError, KeyError, TypeError, requests.RequestException) as exc:
            return {"id": cfg["id"], "error": type(exc).__name__}, []

    with ThreadPoolExecutor(max_workers=8) as pool:
        yield from pool.map(fetch, configs)
