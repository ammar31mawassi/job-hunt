"""Read the public Secret Hunter category cards as discovery leads."""

import re
from contextlib import contextmanager
from urllib.parse import urljoin, urlsplit

import requests
from bs4 import BeautifulSoup
from playwright.sync_api import Error as BrowserError, sync_playwright

from extract import public_url
from screening import normalized, relevant_title, seniority_blocked

ORIGIN = "https://secrethunter.io"
HOSTS = {"secrethunter.io", "api.secrethunter.io"}
JOB_PATH = re.compile(r"^/jobs/(?!role(?:/|$))[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)?/?$")
CARD_SELECTOR = 'a[href^="/jobs/"]:not([href^="/jobs/role/"])'
CATEGORIES = ("student-software", "junior-software")


def local_read_only(route):
    request = route.request
    url = urlsplit(request.url)
    if (url.scheme == "https" and url.netloc in HOSTS and request.method == "GET"
            and request.resource_type in {"document", "script", "stylesheet", "fetch", "xhr"}
            and (request.resource_type != "document" or url.hostname == "secrethunter.io")):
        route.continue_()
    else:
        route.abort()


@contextmanager
def public_browser():
    for host in HOSTS:
        public_url(f"https://{host}/")
    with sync_playwright() as playwright, playwright.chromium.launch(timeout=10000) as browser:
        page = browser.new_page(service_workers="block")
        page.route("**/*", local_read_only)
        yield page


def cards(html, *, allow_senior_roles=False):
    page = BeautifulSoup(html, "html.parser")
    for anchor in page.select(CARD_SELECTOR):
        path = urlsplit(anchor["href"]).path
        fields = [node.get_text(" ", strip=True) for node in anchor.select("span")]
        if not JOB_PATH.fullmatch(path) or len(fields) < 2:
            continue
        title, company = fields[:2]
        if relevant_title(title) and company and not seniority_blocked(title, allow_senior_roles=allow_senior_roles):
            yield ORIGIN + path.rstrip("/"), {"title": title, "company": company}


def discover(page, web, *, allow_senior_roles=False):
    leads, failures = {}, 0
    for category in CATEGORIES:
        url = f"{ORIGIN}/jobs/role/{category}?lang=en"
        try:
            web.allowed(url)
            response = page.goto(url, wait_until="domcontentloaded", timeout=12000)
            if not response or not response.ok:
                failures += 1
                continue
            page.locator(CARD_SELECTOR).first.wait_for(timeout=9000)
            leads.update(cards(page.content(), allow_senior_roles=allow_senior_roles))
        except (BrowserError, ValueError, requests.RequestException):
            failures += 1
    return leads, failures


def public_application(page, web, lead_url, title):
    if not lead_url.startswith(ORIGIN + "/") or not JOB_PATH.fullmatch(urlsplit(lead_url).path):
        return None
    try:
        web.allowed(lead_url)
        response = page.goto(lead_url, wait_until="domcontentloaded", timeout=6500)
        if not response or not response.ok:
            return None
        page.locator("h1").first.wait_for(timeout=3000)
        if not any(normalized(value) == normalized(title) for value in page.locator("h1").all_text_contents()):
            return None
        if page.get_by_text(re.compile(r"premium job|unlock to view|משרת פרימיום", re.I)).first.is_visible():
            return None
        links = page.get_by_role("link", name=re.compile(r"^(?:apply\b|להגשת מועמדות|הגשת מועמדות)", re.I))
        for link in links.all():
            href = link.get_attribute("href") if link.is_visible() else None
            if href and (target := urlsplit(urljoin(lead_url, href))).scheme == "https" and target.hostname:
                if target.hostname not in HOSTS and not target.hostname.endswith(".secrethunter.io"):
                    return target.geturl()
    except (BrowserError, ValueError, requests.RequestException):
        pass
    return None
