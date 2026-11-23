"""Search, qualify, prepare, and deliver jobs using durable stage boundaries."""

import imaplib
import json
import os
import re
import smtplib
import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

import requests
from digest_mail import DeliveryUncertain
from engine import MODEL, ollama_json
from extract import CVError, public_url
from onboarding import validate_private

from hunt_sources import PostingClosed, Web, fetch_sources, firecrawl_hits, greenhouse_posting, structured, workday_posting
from hunt_mail import credentials, deliver, digest, linkedin_alerts, pdf_bytes
from screening import assess, concepts, entry_title, get_tracks, initial_gate, normalized, tools
from storage import (CV_ROOT, PRIVATE, ROOT, STATE, company_key, database, hash_text, import_history, is_suppressed, job_keys,
                     json_text, now, payload_version, role_key, source_priority, suppress, upsert_job)

CV_URL = os.getenv("CV_URL", "http://127.0.0.1:8012")
CRITIC = os.getenv("CRITIC_MODEL") or MODEL
RATE_VERSION = "2026-11-22.3"


def utc_after(**kwargs):
    return (datetime.now(timezone.utc) + timedelta(**kwargs)).isoformat(timespec="seconds")


def recent_job_cutoff():
    return utc_after(minutes=-115)


def settings():
    cfg = json.loads((ROOT / "preferences.example.json").read_text(encoding="utf-8"))
    cfg.update(json.loads((PRIVATE / "preferences.json").read_text(encoding="utf-8-sig")))
    for name, lo, hi in (("max_age_days", 1, 60), ("minimum_fit", 0, 100), ("max_assess_per_tick", 1, 10),
                         ("max_pdfs_per_tick", 1, 8), ("mail_batch_size", 1, 5)):
        if type(cfg[name]) is not int or not lo <= cfg[name] <= hi:
            raise ValueError(f"{name} must be between {lo} and {hi}")
    for name in ("send_email", "linkedin_alerts", "allow_worldwide_remote", "allow_unspecified_remote",
                 "consider_completed_bachelors"):
        if type(cfg[name]) is not bool:
            raise ValueError(f"{name} must be true or false")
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
    configs = [c for c in configs if c["id"] not in cfg["disabled_sources"]]
    if len({c["id"] for c in configs}) != len(configs):
        raise ValueError("Source IDs must be unique")
    return configs


def save_source(db, result, at):
    prior = db.execute("SELECT failures FROM sources WHERE id=?", (result["id"],)).fetchone()
    count = ((prior["failures"] if prior else 0) + 1) if result.get("error") else 0
    retry = utc_after(hours=min(12, 2 ** min(count - 1, 4))) if count else None
    db.execute("INSERT OR REPLACE INTO sources VALUES (?,?,?,?,?)",
               (result["id"], json_text(result), at, count, retry))


def import_linkedin(db, cfg, web, collected, at):
    if not cfg["linkedin_alerts"]:
        return None
    try:
        alerts = linkedin_alerts(cfg)
    except (OSError, ValueError, RuntimeError, imaplib.IMAP4.error) as exc:
        return {"id": "linkedin-alerts", "error": type(exc).__name__}
    for url, lead in alerts.items():
        db.execute("""INSERT INTO leads(url,title,seen,company) VALUES (?,?,?,?)
                      ON CONFLICT(url) DO UPDATE SET company=excluded.company WHERE company IS NULL OR company=''""",
                   (url, lead["title"], at, lead["company"]))
    matches = 0
    unresolved = db.execute("SELECT * FROM leads WHERE resolved IS NULL AND seen>=? ORDER BY seen DESC LIMIT 30",
                            (utc_after(days=-cfg["max_age_days"]),)).fetchall()
    for index, lead in enumerate(unresolved):
        company = company_key(lead["company"] or "")
        if not company:
            continue
        title = normalized(lead["title"])
        exact = [job for job in collected if normalized(job["title"]) == title and company_key(job["company"]) == company]
        if not exact and index < 3 and os.getenv("FIRECRAWL_API_KEY"):
            try:
                links = firecrawl_hits(f'"{lead["title"]}" "{lead["company"]}" Israel careers -site:linkedin.com')
                for url in links:
                    try:
                        candidate = structured(web, "linkedin-alerts", url)
                        if normalized(candidate["title"]) == title and company_key(candidate["company"]) == company and candidate["direct"]:
                            exact.append(candidate)
                    except (ValueError, TypeError, KeyError, requests.RequestException):
                        continue
            except (ValueError, requests.RequestException):
                pass
        # Keep exact title and employer corroboration across sources.
        if len({role_key(job) for job in exact}) != 1:
            continue
        job = max(exact, key=source_priority)
        job_id = upsert_job(db, job, at)
        db.execute("UPDATE leads SET resolved=? WHERE url=?", (job_id, lead["url"]))
        matches += 1
    return {"id": "linkedin-alerts", "count": len(alerts), "matched_to_posting": matches}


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
    gates = Counter()
    with database() as db:
        alert_result = import_linkedin(db, cfg, web, collected, at) if "linkedin-alerts" not in cooldown else None
        if alert_result:
            results.append(alert_result)
        for result in results:
            save_source(db, result, at)
        denied = set()
        for job in sorted(collected, key=source_priority, reverse=True):
            keys = job_keys(job)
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
                continue
            if is_suppressed(db, job):
                gates["Previously delivered or reviewed"] += 1
                continue
            gates["Eligible for local review"] += 1
            upsert_job(db, job, at)
    return {"sources": results, "cooldown": sorted(cooldown), "screen": gates, "records": len(collected)}


def verify(web, job):
    if job["direct"]:
        # These jobs were already returned by the employer's active postings API in the latest scan.
        public_url(job["url"])
        return job
    url = job["listing_url"] or job["url"]
    fresh = None
    host = urlsplit(job["url"]).hostname or ""
    adapter = None
    if host.endswith(".myworkdayjobs.com"):
        adapter = workday_posting
    elif host in {"boards.greenhouse.io", "job-boards.greenhouse.io"}:
        adapter = greenhouse_posting
    if adapter:
        try:
            fresh = adapter(web, job)
        except PostingClosed:
            raise
        except requests.HTTPError as error:
            if error.response.status_code == 410:
                raise PostingClosed("Workday removed this posting") from error
            if url == job["url"]:
                raise
        except (ValueError, KeyError, requests.RequestException):
            if url == job["url"]:
                raise
    if fresh is None:
        fresh = structured(web, job["source"], url, expected=job)
    if normalized(fresh["title"]) != normalized(job["title"]):
        raise ValueError("Live posting title changed")
    if role_key(fresh) != role_key(job):
        raise ValueError("Live posting employer changed")
    if not fresh["location"]:
        fresh["location"] = job["location"]
    if not fresh["posted"]:
        fresh["posted"] = job["posted"]
    public_url(fresh["url"])
    return dict(fresh, direct=False)


def note_retry(db, row, detail):
    attempts = row["attempts"] + 1
    delay = min(180, 3 * 2 ** min(attempts - 1, 6))
    db.execute("UPDATE jobs SET attempts=?,retry_after=?,detail=? WHERE id=?",
               (attempts, utc_after(minutes=delay), detail, row["id"]))


def defer_verification(db, row, error, stamp):
    # Give stable extraction failures less queue time than newly discovered jobs.
    if isinstance(error, requests.HTTPError):
        detail = f"Posting verification: HTTP {error.response.status_code}"
    elif type(error) is ValueError:
        detail = f"Posting verification: {str(error)[:150]}"
    else:
        detail = f"Posting verification: {type(error).__name__}"
    if row["attempts"] >= 2:
        db.execute("""UPDATE jobs SET status='unverified',attempts=attempts+1,retry_after=?,detail=?,stamp=?
                     WHERE id=?""", (utc_after(hours=24), detail, stamp, row["id"]))
    else:
        note_retry(db, row, detail)
        db.execute("UPDATE jobs SET stamp=? WHERE id=?", (stamp, row["id"]))


def candidate_rows(db, status, *, limit, fresh=True):
    query = """SELECT * FROM jobs WHERE status=? AND mail_id IS NULL AND (retry_after IS NULL OR retry_after<=?)
               AND (?=0 OR last_seen>=?) ORDER BY score DESC, first_seen, id LIMIT ?"""
    return db.execute(query, (status, now(), int(fresh), recent_job_cutoff(), limit)).fetchall()


def refresh_policy(stamp):
    with database() as db:
        db.execute("""UPDATE jobs SET status='new',assessment=NULL,cv_id=NULL,cv_file=NULL,pdf_sha=NULL,
                     score=0,retry_after=NULL,attempts=0,stamp=?,
                     recheck=CASE WHEN status IN ('reject','filtered') THEN 1 ELSE recheck END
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
        return -row["recheck"], -value, row["first_seen"], row["id"]

    counts = Counter(attempted=0, assessed=0, verification_deferred=0, assessment_errors=0)
    for row in sorted(rows, key=priority) + delayed:
        job = json.loads(row["payload"])
        with database() as db:
            if is_suppressed(db, job):
                db.execute("UPDATE jobs SET status='duplicate' WHERE id=?", (row["id"],))
                continue
        counts["attempted"] += 1
        try:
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
    else:
        value = assess(job, cfg, profile, catalog, ollama_json,
                       lambda system, payload, schema: ollama_json(system, payload, schema, model=CRITIC))
    status = "qualified" if value["decision"] == "pass" else value["decision"]
    with database() as db:
        # Keep the source snapshot version. The reviewed snapshot is checked again before delivery.
        db.execute("""UPDATE jobs SET assessment=?,stamp=?,score=?,status=?,attempts=0,retry_after=NULL,detail=?,recheck=0
                     WHERE id=?""",
                   (json_text({"result": value, "job": job}), stamp, value["score"], status, value["why"], row["id"]))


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
            if len(job["description"]) < 350:
                raise ValueError("Description too short for Evidence CV")
            submission = {"url": job["url"]}
            if month := assessment["result"].get("expected_graduation"):
                submission["expected_graduation"] = month
            if not (row["attempts"] % 2 and re.search(r"title|company|posting identity|quote", row["detail"] or "", re.I)):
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


def eligible_for_delivery(db, row, cfg, blocked, web, seen):
    audited = json.loads(row["assessment"])
    job = audited["job"]
    keys = {*job_keys(job), role_key(job)}
    if seen.intersection(keys) or is_suppressed(db, job):
        db.execute("UPDATE jobs SET status='duplicate' WHERE id=?", (row["id"],))
        return None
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
        reason = initial_gate(job, cfg, blocked)
        if reason:
            db.execute("UPDATE jobs SET status='filtered',detail=? WHERE id=?", (reason, row["id"]))
            return None
        raw = pdf_bytes(row, CV_ROOT / "output")
    except PostingClosed:
        db.execute("UPDATE jobs SET status='filtered',detail='Application closed' WHERE id=?", (row["id"],))
        return None
    except (ValueError, KeyError, OSError, requests.RequestException) as exc:
        note_retry(db, row, f"Before delivery: {type(exc).__name__}")
        return None
    seen.update(keys)
    return row, job, audited["result"], raw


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
        message = digest(picks, cfg["mail"], delivery_id, profile=profile)
        # An interrupted send is visible and cannot be automatically replayed.
        (STATE / f"delivery-{delivery_id}.eml").write_bytes(message.as_bytes())
        db.execute("INSERT INTO deliveries(id, created, status) VALUES (?,?,?)", (delivery_id, now(), "sending"))
        db.executemany("UPDATE jobs SET mail_id=?,status='reserved' WHERE id=?",
                       [(delivery_id, pick[0]["id"]) for pick in picks])
    status, detail, message_id = "sent", None, None
    try:
        message_id = deliver(message, cfg)
    except DeliveryUncertain:
        status, detail = "uncertain", "Gmail acceptance is unknown. Check the mailbox for the reserved message."
    except (smtplib.SMTPException, OSError, ValueError, KeyError) as exc:
        status, detail = "failed", type(exc).__name__
    with database() as db:
        db.execute("UPDATE deliveries SET status=?,message_id=?,detail=? WHERE id=?",
                   (status, message_id, detail, delivery_id))
        for row, job, _, _ in picks:
            if status == "failed":
                db.execute("UPDATE jobs SET status='ready',mail_id=NULL WHERE id=?", (row["id"],))
                note_retry(db, row, "Gmail: " + detail)
                continue
            db.execute("UPDATE jobs SET status=? WHERE id=?", (status, row["id"]))
            suppress(db, [*job_keys(job), role_key(job)], "Job Hunt digest " + delivery_id)
    return status


def advance():
    cfg, blocked = settings()
    profile, catalog = validate_private(CV_ROOT / "private", require_seal=True)
    stamp = hash_text(RATE_VERSION + MODEL + CRITIC + (CV_ROOT / "private/approval.json").read_text(encoding="utf-8")
                      + json_text([cfg["minimum_fit"], cfg["preferred_tracks"], blocked, cfg["graduation_by_semesters"],
                                   cfg["consider_completed_bachelors"], cfg["allow_worldwide_remote"],
                                   cfg["allow_unspecified_remote"]]))
    refresh_policy(stamp)
    web = Web()
    ready = cv_status(cfg)
    sent = send_ready(cfg, blocked, web, profile=profile)
    assessed = assess_queue(cfg, blocked, profile, catalog, stamp, web)
    queued = queue_cvs(cfg, blocked)
    return {**assessed, "cv_queued": queued, "cv_ready": ready, "email": sent}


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
    if missing := {MODEL, CRITIC, worker.json()["model"]} - names:
        raise ValueError("Missing local Ollama models " + ", ".join(sorted(missing)))
    if cfg["send_email"] or cfg["linkedin_alerts"]:
        username, password = credentials(cfg)
        if cfg["send_email"]:
            import ssl

            with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ssl.create_default_context(), timeout=15) as server:
                server.login(username, password)
    return {"approved_evidence": True, "models": [MODEL, CRITIC], "source_count": len(source_configs(cfg)),
            "employer_aliases": len(blocked), "gmail": cfg["send_email"], "linkedin_alerts": cfg["linkedin_alerts"]}
