"""Search, qualify, prepare, and deliver jobs using durable stage boundaries."""

import imaplib
import json
import os
import re
import smtplib
import uuid
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from math import isfinite
from pathlib import Path
from urllib.parse import urlsplit

import requests
from digest_mail import DeliveryUncertain
from engine import MODEL, ollama_json
from extract import CVError, public_url
from onboarding import validate_private

from application_materials import GradeSheetError, grade_sheet_attachment, transcript_request
from hunt_sources import (GREENHOUSE_HOSTS, PostingClosed, PostingIncomplete, Web, ensure_complete, fetch_sources,
                          firecrawl_hits, freehire_records, greenhouse_posting, record, search_linkedin_snapshot, structured,
                          verify_linkedin_snapshot, workday_posting)
from hunt_mail import credentials, deliver, digest, hireme_alerts, linkedin_alerts, pdf_bytes, review_digest
from local_models import check_magnitude, magnitude_config, magnitude_json, qwen4_critic, qwen4_status
from screening import EXPERIENCE_LIMIT, assess, concepts, entry_title, get_tracks, initial_gate, normalized, tools
from secret_hunter import BrowserError, discover, public_application, public_browser
from storage import (CV_ROOT, PRIVATE, ROOT, STATE, database, hash_text, import_history, is_suppressed, job_keys,
                     json_text, now, payload_version, role_key, source_priority, suppress, upsert_job)

CV_URL = os.getenv("CV_URL", "http://127.0.0.1:8012")
CRITIC = os.getenv("CRITIC_MODEL") or MODEL
RATE_VERSION = "2026-12-04.1"


def utc_after(**kwargs):
    return (datetime.now(timezone.utc) + timedelta(**kwargs)).isoformat(timespec="seconds")


def recent_job_cutoff():
    return utc_after(minutes=-115)


def settings():
    cfg = json.loads((ROOT / "preferences.example.json").read_text(encoding="utf-8"))
    cfg.update(json.loads((PRIVATE / "preferences.json").read_text(encoding="utf-8-sig")))
    for name, lo, hi in (("max_age_days", 1, 60), ("minimum_fit", 0, 100), ("minimum_review_fit", 0, 100), ("max_assess_per_tick", 1, 10),
                         ("max_pdfs_per_tick", 1, 8), ("mail_batch_size", 1, 5)):
        if type(cfg[name]) is not int or not lo <= cfg[name] <= hi:
            raise ValueError(f"{name} must be between {lo} and {hi}")
    for name in ("send_email", "send_review_email", "linkedin_alerts", "hireme_alerts", "allow_worldwide_remote", "allow_unspecified_remote",
                 "consider_completed_bachelors", "allow_senior_roles", "secret_hunter"):
        if type(cfg[name]) is not bool:
            raise ValueError(f"{name} must be true or false")
    grade = cfg["confirmed_gpa_floor"]
    if grade is not None and (type(grade) is not int or not 0 <= grade <= 100):
        raise ValueError("confirmed_gpa_floor must be a whole number from 0 to 100 or null")
    for name in ("professional_experience_years", "max_project_experience_gap_years"):
        value = cfg[name]
        if value is None and name == "max_project_experience_gap_years":
            continue
        if type(value) not in {int, float} or value < 0 or not isfinite(value):
            raise ValueError(f"{name} must be a finite, non-negative number")
    plan = cfg["graduation_by_semesters"]
    if not isinstance(plan, dict) or any(not re.fullmatch(r"[1-9]|1[0-2]", count)
            or not isinstance(month, str) or not re.fullmatch(r"20[0-9]{2}-(?:0[1-9]|1[0-2])", month)
            for count, month in plan.items()):
        raise ValueError("graduation_by_semesters must map semester counts to approved YYYY-MM dates")
    blocked = json.loads((CV_ROOT / "private/employer-blacklist.json").read_text(encoding="utf-8-sig"))
    values = list(cfg["blocked_companies"])
    for company in blocked["companies"]:
        values.extend([company["name"], *company.get("aliases", [])])
    aliases = sorted({normalized(value) for value in values if value})
    return cfg, aliases


def source_configs(cfg):
    configs = json.loads((ROOT / "sources.json").read_text(encoding="utf-8")) + cfg["additional_sources"]
    configs = [dict(c, allow_senior_roles=cfg.get("allow_senior_roles", False))
               for c in configs if c["id"] not in cfg["disabled_sources"]]
    if len({c["id"] for c in configs}) != len(configs):
        raise ValueError("Source IDs must be unique")
    return configs


def save_source(db, result, at):
    prior = db.execute("SELECT failures FROM sources WHERE id=?", (result["id"],)).fetchone()
    count = ((prior["failures"] if prior else 0) + 1) if result.get("error") else 0
    retry = utc_after(hours=min(12, 2 ** min(count - 1, 4))) if count else None
    db.execute("INSERT OR REPLACE INTO sources VALUES (?,?,?,?,?)",
               (result["id"], json_text(result), at, count, retry))


def remember_alerts(db, alerts, at):
    db.executemany("""INSERT INTO leads(url,title,seen,company) VALUES (?,?,?,?)
                      ON CONFLICT(url) DO UPDATE SET title=excluded.title,company=excluded.company
                      WHERE excluded.company!=''""",
                   [(url, lead["title"], at, lead["company"]) for url, lead in alerts.items()])


def unique_alert_posting(candidates, *, minimum_priority=1):
    priority = max(map(source_priority, candidates), default=0)
    best = {job["url"]: job for job in candidates if source_priority(job) == priority}
    return next(iter(best.values())) if len(best) == 1 and priority >= minimum_priority else None


def import_secret_hunter(cfg, web, collected, at):
    source = "secret-hunter"
    by_role = defaultdict(list)
    for job in collected:
        by_role[role_key(job)].append(job)
    links = defaultdict(list)
    checked = []
    try:
        with public_browser() as page:
            leads, failures = discover(page, web, allow_senior_roles=cfg["allow_senior_roles"])
            if not leads and failures:
                return {"id": source, "error": "Public categories did not load"}, {}
            with database() as db:
                remember_alerts(db, leads, at)
                unresolved = db.execute("""SELECT * FROM leads WHERE resolved IS NULL AND seen>=?
                                           AND url GLOB 'https://secrethunter.io/jobs/*' ORDER BY checked, seen DESC""",
                                        (utc_after(days=-cfg["max_age_days"]),)).fetchall()
            for lead in unresolved:
                job = unique_alert_posting(by_role[role_key(lead)], minimum_priority=2)
                if job is None and len(checked) < 3 and (not lead["checked"] or lead["checked"] <= utc_after(hours=-24)):
                    try:
                        if url := public_application(page, web, lead["url"], lead["title"]):
                            candidate = record(source, lead["title"], lead["company"], url, "")
                            job = verify(web, candidate)
                        elif not checked and os.getenv("FIRECRAWL_API_KEY"):
                            found = search_alert_employer(web, lead, role_key(lead))
                            if found:
                                job = dict(found, source=source)
                        if job is not None:
                            collected.append(job)
                            by_role[role_key(job)].append(job)
                    except (ValueError, TypeError, KeyError, requests.RequestException):
                        job = None
                    checked.append((at, "Public card has no verified employer posting" if job is None else None, lead["url"]))
                if job is not None:
                    links[job["url"]].append(lead["url"])
    except (BrowserError, ValueError, requests.RequestException) as exc:
        return {"id": source, "error": type(exc).__name__}, {}
    with database() as db:
        db.executemany("UPDATE leads SET checked=?,last_error=? WHERE url=?", checked)
    return {"id": source, "count": len(leads), "matched_to_posting": sum(map(len, links.values())),
            "detail_errors": failures}, links


def import_linkedin(cfg, web, collected, at):
    try:
        alerts = linkedin_alerts(cfg)
    except (OSError, ValueError, RuntimeError, imaplib.IMAP4.error) as exc:
        return {"id": "linkedin-alerts", "error": type(exc).__name__}, {}
    cutoff = utc_after(days=-cfg["max_age_days"])
    with database() as db:
        remember_alerts(db, alerts, at)
        unresolved = db.execute("""SELECT * FROM leads WHERE resolved IS NULL AND seen>=? AND coalesce(company,'')!=''
                                   AND url GLOB 'https://www.linkedin.com/jobs/view/*'
                                   ORDER BY checked, seen DESC, rowid""", (cutoff,)).fetchall()
        active = db.execute("""SELECT id, payload FROM jobs WHERE last_seen>=? AND mail_id IS NULL
                               AND json_extract(payload,'$.source')='linkedin-alerts'
                               AND json_extract(payload,'$.url') LIKE 'https://www.linkedin.com/jobs/view/%'
                               AND (status IN ('new','hold','unverified','qualified','cv','ready')
                                    OR (status='filtered' AND detail='Requires prior professional experience'))
                               ORDER BY last_seen""", (cutoff,)).fetchall()

    by_role, links = defaultdict(list), defaultdict(list)
    for job in collected:
        by_role[role_key(job)].append(job)
    searched, id_matches = [], 0
    for lead in unresolved:
        key = role_key(lead)
        candidates = by_role[key]
        job = unique_alert_posting(candidates, minimum_priority=2)
        if job is None and len(searched) < 10 and (not lead["checked"] or lead["checked"] <= utc_after(hours=-6)):
            searched.append((at, lead["url"]))
            try:
                snapshot = search_linkedin_snapshot(web, lead["url"], lead["title"], lead["company"])
                if snapshot and role_key(snapshot) == key:
                    job = snapshot
                    id_matches += 1
            except (ValueError, TypeError, KeyError, requests.RequestException):
                pass
            if job is None and len(searched) <= 3 and os.getenv("FIRECRAWL_API_KEY"):
                job = search_alert_employer(web, lead, key)
        if job:
            links[job["url"]].append(lead["url"])
            if job not in candidates:
                collected.append(job)
    matches = sum(map(len, links.values()))
    active = [(row["id"], json.loads(row["payload"])) for row in active]
    closed = []
    for job_id, job in [(job_id, job) for job_id, job in active if job["url"] in alerts][:20]:
        try:
            fresh = verify_linkedin_snapshot(web, job)
            if role_key(fresh) == role_key(job):
                collected.append(fresh)
                links[job["url"]].append(job["url"])
        except PostingClosed:
            closed.append((job_id,))
        except (ValueError, TypeError, KeyError, requests.RequestException):
            continue
    with database() as db:
        db.executemany("UPDATE leads SET checked=? WHERE url=?", searched)
        db.executemany("UPDATE jobs SET status='filtered', detail='Application closed' WHERE id=?", closed)
    return {"id": "linkedin-alerts", "count": len(alerts), "matched_to_posting": matches,
            "matched_by_job_id": id_matches}, links


def search_alert_employer(web, lead, key):
    try:
        links = firecrawl_hits(f'"{lead["title"]}" "{lead["company"]}" Israel careers -site:linkedin.com')
    except (ValueError, requests.RequestException):
        return None
    matches = {}
    for url in links:
        try:
            job = structured(web, "linkedin-alerts", url)
            if job["direct"] and role_key(job) == key:
                matches[job["url"]] = ensure_complete(job)
        except (ValueError, TypeError, KeyError, requests.RequestException):
            continue
    return next(iter(matches.values())) if len(matches) == 1 else None


def read_hireme_posting(web, lead, candidates):
    key = role_key(lead)
    reason = "HireMe preview needs the full employer posting"

    try:
        query = f'{lead["title"]} {lead["company"]}'
        candidates = [*candidates, *(job for job in freehire_records(
            web, {"id": "hireme-alerts", "query": query}, pages=1) if role_key(job) == key)]
    except (ValueError, TypeError, KeyError, requests.RequestException):
        pass
    match = unique_alert_posting(candidates)
    if match:
        try:
            return verify(web, dict(match, source="hireme-alerts", direct=False)), None
        except (ValueError, TypeError, KeyError, requests.RequestException):
            pass
    if os.getenv("FIRECRAWL_API_KEY") and (job := search_alert_employer(web, lead, key)):
        return dict(job, source="hireme-alerts", direct=False), None
    return None, reason + ("; several employer matches" if not match and candidates else "; no verified match elsewhere")


def import_hireme(cfg, web, collected, at):
    try:
        alerts = hireme_alerts(cfg)
    except (OSError, ValueError, RuntimeError, imaplib.IMAP4.error) as exc:
        return {"id": "hireme-alerts", "error": type(exc).__name__}, {}
    cutoff = utc_after(days=-cfg["max_age_days"])
    with database() as db:
        remember_alerts(db, alerts, at)
        leads = db.execute("""SELECT * FROM leads WHERE resolved IS NULL AND seen>=?
                              AND url GLOB 'https://hiremetech.com/en-il/job/*'
                              ORDER BY checked, seen DESC, rowid""", (cutoff,)).fetchall()
        saved = [json.loads(row[0]) for row in db.execute("SELECT payload FROM jobs WHERE last_seen>=?", (cutoff,))]
        active = db.execute("""SELECT jobs.id,jobs.payload,leads.url FROM jobs JOIN leads ON leads.resolved=jobs.id
                               WHERE leads.url GLOB 'https://hiremetech.com/en-il/job/*'
                               AND leads.seen>=? AND json_extract(payload,'$.source')='hireme-alerts'
                               AND status IN ('new','hold','unverified','qualified','cv','ready')
                               ORDER BY jobs.last_seen LIMIT 12""", (cutoff,)).fetchall()
    by_role, saved_by_role, links = defaultdict(list), defaultdict(list), defaultdict(list)
    for job in collected:
        if urlsplit(job["url"]).hostname != "www.linkedin.com":
            by_role[role_key(job)].append(job)
    for job in saved:
        if job["source"] != "hireme-alerts" and urlsplit(job["url"]).hostname != "www.linkedin.com":
            saved_by_role[role_key(job)].append(job)
    checked, unreadable, closed = [], [], []
    for lead in leads:
        key = role_key(lead)
        job = unique_alert_posting(by_role[key], minimum_priority=2)
        if not job and len(checked) < 12 and (not lead["checked"] or lead["checked"] <= utc_after(hours=-6)):
            job, reason = read_hireme_posting(web, lead, by_role[key] or saved_by_role[key])
            checked.append((at, reason, lead["url"]))
            if reason:
                unreadable.append({k: lead[k] for k in ("url", "title", "company")} | {"reason": reason})
        if job:
            links[job["url"]].append(lead["url"])
            if job not in collected:
                collected.append(job)
    matches = sum(map(len, links.values()))
    for row in active:
        job = json.loads(row["payload"])
        try:
            fresh = verify(web, job)
            if fresh not in collected:
                collected.append(fresh)
            links[fresh["url"]].append(row["url"])
        except PostingClosed:
            closed.append((row["id"],))
        except (ValueError, TypeError, KeyError, requests.RequestException):
            continue
    with database() as db:
        db.executemany("UPDATE leads SET checked=?,last_error=? WHERE url=?", checked)
        db.executemany("UPDATE jobs SET status='filtered',detail='Application closed' WHERE id=?", closed)
    return {"id": "hireme-alerts", "count": len(alerts), "matched_to_posting": matches,
            "unreadable": unreadable}, links


def scan():
    cfg, blocked = settings()
    at, web = now(), Web()
    collected, results = [], []
    with database() as db:
        import_history(db, cfg)
        cooldown = {row[0] for row in db.execute("SELECT id FROM sources WHERE retry_after>?", (at,))}
    for result, jobs in fetch_sources(web, [c for c in source_configs(cfg) if c["id"] not in cooldown]):
        results.append(result)
        collected.extend(jobs)
    alert_links = {}
    if cfg.get("secret_hunter") and "secret-hunter" not in cooldown:
        secret_result, alert_links = import_secret_hunter(cfg, web, collected, at)
        results.append(secret_result)
    if cfg["linkedin_alerts"] and "linkedin-alerts" not in cooldown:
        alert_result, linkedin_links = import_linkedin(cfg, web, collected, at)
        results.append(alert_result)
        for url, links in linkedin_links.items():
            alert_links.setdefault(url, []).extend(links)
    if cfg["hireme_alerts"] and "hireme-alerts" not in cooldown:
        alert_result, hireme_links = import_hireme(cfg, web, collected, at)
        results.append(alert_result)
        for url, links in hireme_links.items():
            alert_links.setdefault(url, []).extend(links)
    gates = Counter()
    with database() as db:
        for result in results:
            save_source(db, result, at)
        denied = set()
        for job in sorted(collected, key=source_priority, reverse=True):
            keys = job_keys(job)
            links = alert_links.pop(job["url"], [])
            if denied.intersection(keys):
                continue
            reason = initial_gate(job, cfg, blocked)
            if reason:
                gates[reason] += 1
                # An authoritative edit can revoke a previously queued assessment or CV.
                if job["direct"]:
                    denied.update(keys)
                    for alias in keys:
                        db.execute("""UPDATE jobs SET status='filtered',detail=?,last_seen=? WHERE mail_id IS NULL
                                      AND status!='dismissed' AND id IN (SELECT job_id FROM aliases WHERE alias=?)""",
                                   (reason, at, alias))
                if not links:
                    continue
            if is_suppressed(db, job):
                if not reason:
                    gates["Previously delivered or reviewed"] += 1
                if links:
                    db.executemany("""UPDATE leads SET last_error=NULL,resolved=(SELECT job_id FROM aliases WHERE alias=?)
                                     WHERE url=?""", [(keys[0], url) for url in links])
                continue
            if not reason:
                gates["Eligible for local review"] += 1
            job_id = upsert_job(db, job, at)
            if reason:
                db.execute("""UPDATE jobs SET status='filtered',detail=? WHERE id=? AND mail_id IS NULL
                              AND status!='dismissed'""", (reason, job_id))
            else:
                db.execute("""UPDATE jobs SET status='new',detail=NULL,assessment=NULL,score=0,cv_id=NULL,cv_file=NULL,
                             pdf_sha=NULL,attempts=0,retry_after=NULL,recheck=1 WHERE id=? AND mail_id IS NULL
                             AND status='filtered' AND detail IN (?, 'Senior or management title')""",
                           (job_id, EXPERIENCE_LIMIT))
            db.executemany("UPDATE leads SET resolved=?,last_error=NULL WHERE url=?", [(job_id, url) for url in links])
    return {"sources": results, "cooldown": sorted(cooldown), "screen": gates, "records": len(collected)}


def verify(web, job):
    if job["direct"]:
        # These jobs were already returned by the employer's active postings API in the latest scan.
        public_url(job["url"])
        return ensure_complete(job)
    url = job["listing_url"] or job["url"]
    employer = job["url"]
    host = urlsplit(employer).hostname or ""
    if host == "www.linkedin.com" and job["source"] == "linkedin-alerts":
        fresh = verify_linkedin_snapshot(web, job)
    else:
        try:
            if host.endswith(".myworkdayjobs.com"):
                fresh = workday_posting(web, job)
            elif host in GREENHOUSE_HOSTS:
                fresh = greenhouse_posting(web, job)
            else:
                fresh = structured(web, job["source"], employer, expected=job)
            ensure_complete(fresh)
        except PostingClosed:
            raise
        except requests.HTTPError as error:
            if error.response.status_code in {404, 410}:
                raise PostingClosed("Employer removed this posting") from error
            if employer == url or (error.response.status_code not in {403, 429} and error.response.status_code < 500):
                raise
            fresh = structured(web, job["source"], url, expected=job)
        except (PostingIncomplete, requests.Timeout, requests.ConnectionError):
            if employer == url:
                raise
            fresh = structured(web, job["source"], url, expected=job)
    if normalized(fresh["title"]) != normalized(job["title"]):
        raise ValueError("Live posting title changed")
    if role_key(fresh) != role_key(job):
        raise ValueError("Live posting employer changed")
    if normalized(job["company"]) != normalized(fresh["company"]) or job.get("source_company"):
        fresh["source_company"] = job.get("source_company", job["company"])
    if not fresh["location"]:
        fresh["location"] = job["location"]
    if not fresh["posted"]:
        fresh["posted"] = job["posted"]
    public_url(fresh["url"])
    return ensure_complete(dict(fresh, direct=False))


def note_retry(db, row, detail):
    attempts = row["attempts"] + 1
    delay = min(180, 3 * 2 ** min(attempts - 1, 6))
    db.execute("UPDATE jobs SET attempts=?,retry_after=?,detail=? WHERE id=?",
               (attempts, utc_after(minutes=delay), detail, row["id"]))


def defer_verification(db, row, error, stamp):
    # Give stable extraction failures less queue time than newly discovered jobs.
    if isinstance(error, requests.HTTPError):
        detail = f"Posting verification: HTTP {error.response.status_code}"
    elif isinstance(error, ValueError):
        detail = f"Posting verification: {str(error)[:150]}"
    else:
        detail = f"Posting verification: {type(error).__name__}"
    if isinstance(error, PostingIncomplete):
        db.execute("""UPDATE jobs SET status='unverified',attempts=attempts+1,retry_after=?,detail=?,stamp=?,
                     assessment=NULL,score=0,cv_id=NULL,cv_file=NULL,pdf_sha=NULL WHERE id=?""",
                   (utc_after(hours=24), detail, stamp, row["id"]))
    elif row["attempts"] >= 2:
        db.execute("""UPDATE jobs SET status='unverified',attempts=attempts+1,retry_after=?,detail=?,stamp=?
                     WHERE id=?""", (utc_after(hours=24), detail, stamp, row["id"]))
    else:
        note_retry(db, row, detail)
        db.execute("UPDATE jobs SET stamp=? WHERE id=?", (stamp, row["id"]))


def candidate_rows(db, status, *, limit, fresh=True):
    query = """SELECT * FROM jobs WHERE status=? AND mail_id IS NULL AND (retry_after IS NULL OR retry_after<=?)
               AND (?=0 OR last_seen>=? OR (prepare_requested=1 AND status IN ('new','unverified')))
               ORDER BY prepare_requested DESC, score DESC, first_seen, id LIMIT ?"""
    return db.execute(query, (status, now(), int(fresh), recent_job_cutoff(), limit)).fetchall()


def refresh_policy(stamp):
    with database() as db:
        db.execute("""UPDATE jobs SET status='new',assessment=NULL,cv_id=NULL,cv_file=NULL,pdf_sha=NULL,
                     score=0,retry_after=NULL,attempts=0,stamp=?,
                     recheck=CASE WHEN status IN ('hold','reject','filtered') THEN 1 ELSE recheck END
                     WHERE coalesce(stamp,'')!=? AND mail_id IS NULL
                     AND (status IN ('hold','reject','qualified','ready','cv')
                          OR (status='filtered' AND detail='Israel work location is unconfirmed'))""", (stamp, stamp))
        db.execute("""UPDATE jobs SET status='new',attempts=0,retry_after=NULL,detail=NULL,stamp=?
                     WHERE mail_id IS NULL AND status IN ('new','unverified') AND attempts>0
                     AND coalesce(stamp,'')!=?""", (stamp, stamp))


def assess_queue(cfg, blocked, profile, catalog, stamp, web):
    with database() as db:
        rows = candidate_rows(db, "new", limit=2000)
        delayed = candidate_rows(db, "unverified", limit=cfg["max_assess_per_tick"])
    known = " ".join(profile["skills"])
    known_tools, known_concepts = tools(known), concepts(known)

    def priority(row):
        job = json.loads(row["payload"])
        track = get_tracks(job["title"], cfg["preferred_tracks"])
        position = cfg["preferred_tracks"].index(track[0]) if track else 0
        technical = 3 * len(tools(job["description"]).intersection(known_tools))
        technical += len(concepts(job["description"]).intersection(known_concepts))
        value = 23 * entry_title(job["title"]) + 4 * source_priority(job) - 2 * position + min(technical, 20)
        return -row["prepare_requested"], -row["recheck"], -value, row["first_seen"], row["id"]

    counts = Counter(attempted=0, assessed=0, verification_deferred=0, assessment_errors=0)
    for row in sorted(rows, key=priority) + delayed:
        job = json.loads(row["payload"])
        with database() as db:
            if is_suppressed(db, job):
                db.execute("UPDATE jobs SET status='duplicate' WHERE id=?", (row["id"],))
                continue
        counts["attempted"] += 1
        try:
            if row["prepare_requested"] and row["last_seen"] < recent_job_cutoff() and job["direct"]:
                job = dict(job, direct=False)
            job = verify(web, job)
        except PostingClosed:
            with database() as db:
                db.execute("UPDATE jobs SET status='filtered',detail='Application closed' WHERE id=?", (row["id"],))
        except (CVError, KeyError, TypeError, OSError, requests.RequestException, ValueError) as exc:
            with database() as db:
                defer_verification(db, row, exc, stamp)
            counts["verification_deferred"] += 1
        else:
            try:
                evaluate_job(row, job, cfg, blocked, profile, catalog, stamp)
                counts["assessed"] += 1
            except (CVError, KeyError, TypeError, OSError, requests.RequestException, ValueError) as exc:
                with database() as db:
                    note_retry(db, row, f"Assessment: {type(exc).__name__}")
                    db.execute("UPDATE jobs SET stamp=? WHERE id=?", (stamp, row["id"]))
                counts["assessment_errors"] += 1
        if counts["attempted"] >= cfg["max_assess_per_tick"]:
            break
    return dict(counts)


def evaluate_job(row, job, cfg, blocked, profile, catalog, stamp):
    reason = initial_gate(job, cfg, blocked)
    if reason:
        value = {"decision": "reject", "why": reason, "score": 0}
    elif os.getenv("HUNT_MODEL_PROVIDER") == "magnitude":
        value = assess(job, cfg, profile, catalog, magnitude_json, magnitude_json)
    else:
        value = assess(job, cfg, profile, catalog, ollama_json,
                       lambda system, payload, schema: ollama_json(system, payload, schema, model=CRITIC),
                       second_look=qwen4_critic if os.getenv("QWEN4_CRITIC_KEY") else None)
    status = "qualified" if value["decision"] == "pass" else value["decision"]
    with database() as db:
        current = db.execute("SELECT status,prepare_requested FROM jobs WHERE id=?", (row["id"],)).fetchone()
        if current["status"] == "dismissed":
            return
        requested = bool(current["prepare_requested"])
        if requested and status in {"qualified", "hold"}:
            value["user_requested"] = True
            status = "qualified"
        # Keep the source snapshot version. The reviewed snapshot is checked again before delivery.
        db.execute("""UPDATE jobs SET assessment=?,stamp=?,score=?,status=?,attempts=0,retry_after=NULL,detail=?,recheck=0,
                         last_seen=CASE WHEN prepare_requested=1 AND ?='qualified' THEN ? ELSE last_seen END
                     WHERE id=?""",
                   (json_text({"result": value, "job": job}), stamp, value["score"], status, value["why"], status, now(), row["id"]))


def cv_status(cfg):
    with database() as db:
        rows = candidate_rows(db, "cv", fresh=False, limit=cfg["max_pdfs_per_tick"] * 3)
    completed = 0
    for row in rows:
        try:
            response = requests.get(f"{CV_URL}/jobs/{row['cv_id']}", timeout=7)
            response.raise_for_status()
            status = response.json()
            if status["status"] in {"queued", "running"}:
                continue
            with database() as db:
                if status["status"] == "failed":
                    db.execute("UPDATE jobs SET status='qualified',cv_id=NULL WHERE id=?", (row["id"],))
                    note_retry(db, row, f"Evidence CV: {status.get('error', 'generation failed')[:220]}")
                    continue
                name = status["filename"]
                if status["status"] != "completed" or not status["checks"] or Path(name).name != name or "\\" in name:
                    raise ValueError("Evidence CV returned an invalid completed result")
                audit = json.loads((CV_ROOT / "output" / Path(name).with_suffix(".audit.json")).read_text(encoding="utf-8"))
                pdf_sha = audit["pdf_sha256"]
                assessment = json.loads(row["assessment"])
                reviewed = assessment["job"]
                identity = audit["analysis"]
                if audit["job_url"] != reviewed["url"] or role_key(identity) != role_key(reviewed):
                    db.execute("UPDATE jobs SET status='qualified',cv_id=NULL WHERE id=?", (row["id"],))
                    note_retry(db, row, "Evidence CV: posting identity differs from the reviewed role")
                    continue
                if requested := assessment["result"].get("expected_graduation"):
                    if audit.get("expected_graduation") != requested:
                        db.execute("UPDATE jobs SET status='qualified',cv_id=NULL WHERE id=?", (row["id"],))
                        note_retry(db, row, "Evidence CV: graduation date differs from the reviewed plan")
                        continue
                pdf_bytes({"cv_file": name, "pdf_sha": pdf_sha}, CV_ROOT / "output")
                db.execute("""UPDATE jobs SET status='ready',cv_file=?,pdf_sha=?,attempts=0,retry_after=NULL,detail=NULL
                             WHERE id=?""", (name, pdf_sha, row["id"]))
                completed += 1
        except (ValueError, KeyError, OSError, requests.RequestException) as exc:
            with database() as db:
                if isinstance(exc, requests.HTTPError) and exc.response.status_code == 404:
                    db.execute("UPDATE jobs SET status='qualified',cv_id=NULL WHERE id=?", (row["id"],))
                note_retry(db, row, f"CV status: {type(exc).__name__}")
    return completed


def queue_cvs(cfg, blocked):
    with database() as db:
        pending = db.execute("SELECT COUNT(*) FROM jobs WHERE status='cv'").fetchone()[0]
        limit = max(0, cfg["max_pdfs_per_tick"] - pending)
        rows = candidate_rows(db, "qualified", limit=limit)
    count = 0
    for row in rows:
        assessment = json.loads(row["assessment"])
        job = assessment["job"]
        with database() as db:
            if is_suppressed(db, job) or initial_gate(job, cfg, blocked):
                db.execute("UPDATE jobs SET status='filtered' WHERE id=?", (row["id"],))
                continue
            try:
                ensure_complete(job)
            except PostingIncomplete as exc:
                defer_verification(db, row, exc, row["stamp"])
                continue
            except PostingClosed:
                db.execute("UPDATE jobs SET status='filtered',detail='Application closed' WHERE id=?", (row["id"],))
                continue
        try:
            if len(job["description"]) < 350:
                raise ValueError("Description too short for Evidence CV")
            submission = {"url": job["url"]}
            if month := assessment["result"].get("expected_graduation"):
                submission["expected_graduation"] = month
            if (urlsplit(job["url"]).hostname == "www.linkedin.com" or
                    not (row["attempts"] % 2 and re.search(r"title|company|posting identity|quote", row["detail"] or "", re.I))):
                submission["description"] = (f"Job title: {job['title']}\nEmployer: {job['company']}\n"
                                             f"Location: {job['location']}\nJob description\n{job['description']}")
            response = requests.post(f"{CV_URL}/jobs", json=submission, timeout=(4, 12))
            response.raise_for_status()
            cv_id = response.json()["id"]
            if not re.fullmatch(r"[a-f0-9]{32}", cv_id):
                raise ValueError("CV worker returned malformed ID")
            with database() as db:
                db.execute("UPDATE jobs SET status='cv',cv_id=?,retry_after=NULL WHERE id=?", (cv_id, row["id"]))
            count += 1
        except (ValueError, KeyError, requests.RequestException) as exc:
            with database() as db:
                note_retry(db, row, f"CV submission: {type(exc).__name__}")
    return count


def posting_for_delivery(db, row, job, cfg, blocked, web):
    if job["direct"]:
        source = db.execute("SELECT checked, failures FROM sources WHERE id=?", (job["source"],)).fetchone()
        if source and (source["failures"] or source["checked"] > row["last_seen"]):
            note_retry(db, row, "Waiting for the employer feed to reconfirm this listing")
            return None
    try:
        if not job["direct"]:
            fresh = verify(web, job)
            if payload_version(fresh) != payload_version(job):
                db.execute("UPDATE jobs SET status='new',assessment=NULL,cv_id=NULL,cv_file=NULL,pdf_sha=NULL WHERE id=?",
                           (row["id"],))
                return None
            job = fresh
        ensure_complete(job)
        reason = initial_gate(job, cfg, blocked)
        if reason:
            db.execute("UPDATE jobs SET status='filtered',detail=? WHERE id=?", (reason, row["id"]))
            return None
        return job
    except PostingClosed:
        db.execute("UPDATE jobs SET status='filtered',detail='Application closed' WHERE id=?", (row["id"],))
        return None
    except PostingIncomplete as exc:
        defer_verification(db, row, exc, row["stamp"])
        return None
    except (ValueError, KeyError, OSError, requests.RequestException) as exc:
        note_retry(db, row, f"Before delivery: {type(exc).__name__}")
        return None


def eligible_for_delivery(db, row, cfg, blocked, web, seen):
    audited = json.loads(row["assessment"])
    job = audited["job"]
    keys = {*job_keys(job), role_key(job)}
    if seen.intersection(keys) or is_suppressed(db, job):
        db.execute("UPDATE jobs SET status='duplicate' WHERE id=?", (row["id"],))
        return None
    job = posting_for_delivery(db, row, job, cfg, blocked, web)
    if job is None:
        return None
    try:
        raw = pdf_bytes(row, CV_ROOT / "output")
        mode = transcript_request(job["description"])
        grade_sheet = (mode, grade_sheet_attachment(raw, PRIVATE / "grade-sheet.pdf", mode)) if mode else None
    except GradeSheetError as exc:
        note_retry(db, row, str(exc))
        return None
    except (ValueError, KeyError, OSError) as exc:
        note_retry(db, row, f"Before delivery: {type(exc).__name__}")
        return None
    seen.update(keys)
    return row, job, audited["result"], raw, grade_sheet


def delivery_outcome(message, cfg):
    try:
        return "sent", None, deliver(message, cfg)
    except DeliveryUncertain:
        return "uncertain", "Gmail acceptance is unknown. Check the mailbox for the reserved message.", None
    except (smtplib.SMTPException, OSError, ValueError, KeyError) as exc:
        return "failed", type(exc).__name__, None


def send_ready(cfg, blocked, web, *, profile=None):
    if not cfg["send_email"]:
        return "preview only"
    picks = []
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        rows = candidate_rows(db, "ready", limit=25)
        seen = set()
        for row in rows:
            pick = eligible_for_delivery(db, row, cfg, blocked, web, seen)
            if pick:
                picks.append(pick)
            if len(picks) >= cfg["mail_batch_size"]:
                break
        if not picks:
            return "no verified new matches"
        delivery_id = uuid.uuid4().hex
        grade_sheets = {row["id"]: sheet for row, _, _, _, sheet in picks if sheet is not None}
        message = digest([pick[:4] for pick in picks], cfg["mail"], delivery_id, profile=profile, grade_sheets=grade_sheets)
        # An interrupted send is visible and cannot be automatically replayed.
        (STATE / f"delivery-{delivery_id}.eml").write_bytes(message.as_bytes())
        db.execute("INSERT INTO deliveries(id, created, status) VALUES (?,?,?)", (delivery_id, now(), "sending"))
        db.executemany("UPDATE jobs SET mail_id=?,status='reserved' WHERE id=?",
                       [(delivery_id, pick[0]["id"]) for pick in picks])
    status, detail, message_id = delivery_outcome(message, cfg)
    with database() as db:
        db.execute("UPDATE deliveries SET status=?,message_id=?,detail=? WHERE id=?",
                   (status, message_id, detail, delivery_id))
        for row, job, _, _, _ in picks:
            if status == "failed":
                db.execute("UPDATE jobs SET status='ready',mail_id=NULL WHERE id=?", (row["id"],))
                note_retry(db, row, "Gmail: " + detail)
                continue
            db.execute("UPDATE jobs SET status=? WHERE id=?", (status, row["id"]))
            suppress(db, [*job_keys(job), role_key(job)], "Job Hunt digest " + delivery_id)
    return status


def send_review_notices(cfg, blocked, web):
    if not cfg["send_email"] or not cfg["send_review_email"]:
        return {"status": "paused", "jobs": 0}
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("""SELECT 1 FROM deliveries WHERE kind='review' AND status='failed' AND created>=?""",
                      (utc_after(minutes=-15),)).fetchone():
            return {"status": "waiting to retry", "jobs": 0}
        noticed = {row[0] for row in db.execute("SELECT role FROM review_notices")}
        picks = []
        for row in candidate_rows(db, "hold", limit=-1):
            if row["score"] < cfg.get("minimum_review_fit", 45) or not row["assessment"]:
                continue
            audited = json.loads(row["assessment"])
            job = audited["job"]
            key = role_key(job)
            if key in noticed or is_suppressed(db, job):
                continue
            job = posting_for_delivery(db, row, job, cfg, blocked, web)
            if job is not None:
                picks.append((row, job, audited["result"]))
                noticed.add(key)
            if len(picks) >= cfg["mail_batch_size"]:
                break
        if not picks:
            return {"status": "no new review items", "jobs": 0}
        delivery_id = uuid.uuid4().hex
        message = review_digest(picks, cfg["mail"], delivery_id)
        (STATE / f"delivery-{delivery_id}.eml").write_bytes(message.as_bytes())
        db.execute("INSERT INTO deliveries(id,created,status,kind) VALUES (?,?,'sending','review')", (delivery_id, now()))
        db.executemany("INSERT INTO review_notices VALUES (?,?)", [(role_key(job), delivery_id) for _, job, _ in picks])
    status, detail, message_id = delivery_outcome(message, cfg)
    with database() as db:
        db.execute("UPDATE deliveries SET status=?,message_id=?,detail=? WHERE id=?", (status, message_id, detail, delivery_id))
        if status == "failed":
            db.execute("DELETE FROM review_notices WHERE delivery_id=?", (delivery_id,))
    return {"status": status, "jobs": len(picks)}


def advance():
    cfg, blocked = settings()
    profile, catalog = validate_private(CV_ROOT / "private", require_seal=True)
    screening_models = "magnitude:" + magnitude_config()[1] if os.getenv("HUNT_MODEL_PROVIDER") == "magnitude" else MODEL + CRITIC
    if os.getenv("HUNT_MODEL_PROVIDER", "ollama") == "ollama" and os.getenv("QWEN4_CRITIC_KEY"):
        screening_models += f"|qwen4-second-look-v1:{cfg['minimum_review_fit']}"
    stamp = hash_text(RATE_VERSION + screening_models + (CV_ROOT / "private/approval.json").read_text(encoding="utf-8")
                      + json_text([cfg["minimum_fit"], cfg["preferred_tracks"], blocked, cfg["graduation_by_semesters"],
                                   cfg["confirmed_gpa_floor"], cfg["professional_experience_years"],
                                   cfg["max_project_experience_gap_years"], cfg["allow_senior_roles"],
                                   cfg["consider_completed_bachelors"], cfg["allow_worldwide_remote"],
                                   cfg["allow_unspecified_remote"]]))
    refresh_policy(stamp)
    web = Web()
    ready = cv_status(cfg)
    sent = send_ready(cfg, blocked, web, profile=profile)
    assessed = assess_queue(cfg, blocked, profile, catalog, stamp, web)
    queued = queue_cvs(cfg, blocked)
    review_email = send_review_notices(cfg, blocked, web)
    return {**assessed, "cv_queued": queued, "cv_ready": ready, "email": sent, "review_email": review_email}


def doctor():
    cfg, blocked = settings()
    profile, _ = validate_private(CV_ROOT / "private", require_seal=True)
    approved_months = {month for entry in profile["education"] for month in entry.get("expected_graduation_options", [])}
    if set(cfg["graduation_by_semesters"].values()) - approved_months:
        raise ValueError("Each configured graduation month must be approved in Evidence CV")
    worker = requests.get(f"{CV_URL}/health", timeout=8)
    worker.raise_for_status()
    if worker.json().get("cloud_models") is not False:
        raise ValueError("Evidence CV local model could not be confirmed")
    tags = requests.get(os.environ["OLLAMA_URL"] + "/api/tags", timeout=8)
    tags.raise_for_status()
    names = {item["name"] for item in tags.json()["models"]}
    provider = os.getenv("HUNT_MODEL_PROVIDER", "ollama")
    if provider not in {"ollama", "magnitude"}:
        raise ValueError("HUNT_MODEL_PROVIDER must be ollama or magnitude")
    screening = [check_magnitude()] if provider == "magnitude" else [MODEL, CRITIC]
    ollama_models = {worker.json()["model"], *(screening if provider == "ollama" else [])}
    if missing := ollama_models - names:
        raise ValueError("Missing local Ollama models " + ", ".join(sorted(missing)))
    if cfg["send_email"] or cfg["linkedin_alerts"] or cfg["hireme_alerts"]:
        username, password = credentials(cfg)
        if cfg["send_email"]:
            import ssl

            with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ssl.create_default_context(), timeout=15) as server:
                server.login(username, password)
    return {"approved_evidence": True, "models": screening, "model_provider": provider,
            "qwen4_second_look": qwen4_status(),
            "source_count": len(source_configs(cfg)) + int(cfg["secret_hunter"]),
            "employer_aliases": len(blocked), "gmail": cfg["send_email"], "linkedin_alerts": cfg["linkedin_alerts"],
            "hireme_alerts": cfg["hireme_alerts"]}
