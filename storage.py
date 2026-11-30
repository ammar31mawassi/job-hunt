"""Durable job, source, CV and email state."""

import hashlib
import json
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from hunt_sources import canonical, greenhouse_identity
from screening import normalized

ROOT = Path(__file__).resolve().parent
STATE = ROOT / "state"
PRIVATE = ROOT / "private"
CV_ROOT = Path("/cv")


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def hash_text(text):
    return hashlib.sha256(text.encode()).hexdigest()


def json_text(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


@contextmanager
def database():
    STATE.mkdir(exist_ok=True)
    db = sqlite3.connect(STATE / "hunt.sqlite", timeout=15)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript("""
          CREATE TABLE IF NOT EXISTS jobs (
            id INTEGER PRIMARY KEY, payload TEXT NOT NULL, version TEXT NOT NULL, first_seen TEXT NOT NULL,
            last_seen TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'new', assessment TEXT, stamp TEXT,
            cv_id TEXT, cv_file TEXT, pdf_sha TEXT, score INTEGER NOT NULL DEFAULT 0,
            attempts INTEGER NOT NULL DEFAULT 0, retry_after TEXT, detail TEXT, mail_id TEXT,
            prepare_requested INTEGER NOT NULL DEFAULT 0
          );
          CREATE TABLE IF NOT EXISTS aliases (
            alias TEXT PRIMARY KEY, job_id INTEGER NOT NULL REFERENCES jobs(id)
          );
          CREATE TABLE IF NOT EXISTS suppressed (alias TEXT PRIMARY KEY, reason TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS sources (
            id TEXT PRIMARY KEY, result TEXT NOT NULL, checked TEXT NOT NULL, failures INTEGER NOT NULL,
            retry_after TEXT
          );
          CREATE TABLE IF NOT EXISTS runs (
            id INTEGER PRIMARY KEY, stage TEXT NOT NULL, started TEXT NOT NULL, finished TEXT, result TEXT
          );
          CREATE TABLE IF NOT EXISTS leads (
            url TEXT PRIMARY KEY, title TEXT NOT NULL, seen TEXT NOT NULL, resolved INTEGER, company TEXT, checked TEXT,
            last_error TEXT
          );
          CREATE TABLE IF NOT EXISTS deliveries (
            id TEXT PRIMARY KEY, created TEXT NOT NULL, status TEXT NOT NULL, message_id TEXT, detail TEXT,
            kind TEXT NOT NULL DEFAULT 'match'
          );
          CREATE TABLE IF NOT EXISTS review_notices (
            role TEXT PRIMARY KEY, delivery_id TEXT NOT NULL REFERENCES deliveries(id)
          );
          CREATE INDEX IF NOT EXISTS job_queue ON jobs(status, retry_after, last_seen);
        """)
        with db:
            lead_columns = {column[1] for column in db.execute("PRAGMA table_info(leads)")}
            for column in ("company", "checked", "last_error"):
                if column not in lead_columns:
                    db.execute(f"ALTER TABLE leads ADD COLUMN {column} TEXT")
            job_columns = {column[1] for column in db.execute("PRAGMA table_info(jobs)")}
            for column in ("recheck", "prepare_requested"):
                if column not in job_columns:
                    db.execute(f"ALTER TABLE jobs ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0")
            if "kind" not in {column[1] for column in db.execute("PRAGMA table_info(deliveries)")}:
                db.execute("ALTER TABLE deliveries ADD COLUMN kind TEXT NOT NULL DEFAULT 'match'")
            yield db
    finally:
        db.close()


def company_key(company):
    key = re.sub(r"\s+(inc|ltd|limited|llc|corp|corporation)(?:\s+israel)?$", "", normalized(company))
    if re.search(r"\b(?:amazon|annapurna labs)\b", key):
        return "amazon"
    if key == "riverside fm":
        return "riverside"
    if key in {"samsung electronics", "samsung research and development center israel"}:
        return "samsung electronics"
    return key


def job_url_keys(url):
    p = urlsplit(canonical(url))
    keys = ["url:" + p.netloc + p.path + ("?" + p.query if p.query else "")]
    if p.hostname == "www.drushim.co.il":
        keys.append("drushim:" + p.path.split("/")[2])
    if identity := greenhouse_identity(p.geturl()):
        keys.append("greenhouse:" + identity[1])
    if p.hostname and (p.hostname.endswith("myworkdayjobs.com") or "nvidia" in p.hostname):
        match = re.search(r"(?:^|[_-])((?:J?R)?\d{5,})$", p.path.rsplit("/", 1)[-1], re.I)
        if match:
            keys.append("workday:" + p.hostname.split(".")[0] + ":" + match[1].lower())
    return keys


def job_keys(job):
    keys = job_url_keys(job["url"])
    if job.get("listing_url"):
        keys += job_url_keys(job["listing_url"])
    return list(dict.fromkeys(keys))


def role_key(job):
    return "role:" + company_key(job["company"]) + "|" + normalized(job["title"])


def payload_version(job):
    return hash_text(json_text({k: job[k] for k in ("url", "title", "company", "location", "description")}))


def source_priority(job):
    if job["direct"]:
        return 3
    if job["source"].startswith(("goozali", "drushim", "misrotech")):
        return 2
    return 1


def suppress(db, keys, reason):
    db.executemany("INSERT OR IGNORE INTO suppressed VALUES (?,?)", [(key, reason) for key in set(keys)])


def is_suppressed(db, job):
    return any(db.execute("SELECT 1 FROM suppressed WHERE alias=?", (key,)).fetchone()
               for key in [*job_keys(job), role_key(job)])


def import_history(db, cfg):
    old_db = CV_ROOT / "state/discovery/jobs.sqlite"
    if old_db.is_file():
        with sqlite3.connect(old_db.as_uri() + "?mode=ro", uri=True, timeout=10) as old:
            records = old.execute("""
                SELECT DISTINCT j.content FROM jobs j JOIN delivered d
                ON j.key = substr(d.key, 1, instr(d.key, ':')-1)
                UNION SELECT j.content FROM jobs j JOIN outcomes o ON j.key=o.job_key
                WHERE o.status IN ('applied','rejected','dismissed','interview','offer')
            """).fetchall()
        for (row,) in records:
            job = json.loads(row)
            suppress(db, [*job_keys(job), role_key(job)], "Previously delivered or tracked in Evidence CV")
    for url in cfg.get("prior_urls", []):
        suppress(db, job_url_keys(url), "Previously reviewed")


def upsert_job(db, job, at):
    keys = job_keys(job)
    hit = None
    for key in keys:
        hit = db.execute("SELECT jobs.* FROM aliases JOIN jobs ON jobs.id=job_id WHERE alias=?", (key,)).fetchone()
        if hit:
            break
    version = payload_version(job)
    if not hit:
        cursor = db.execute("INSERT INTO jobs(payload,version,first_seen,last_seen) VALUES (?,?,?,?)",
                            (json_text(job), version, at, at))
        job_id = cursor.lastrowid
    else:
        job_id = hit["id"]
        previous = json.loads(hit["payload"])
        if hit["last_seen"] == at and source_priority(previous) >= source_priority(job):
            pass
        elif hit["version"] == version:
            db.execute("UPDATE jobs SET last_seen=?,payload=? WHERE id=?", (at, json_text(job), job_id))
        elif hit["mail_id"] is None and hit["status"] != "dismissed":
            db.execute("""UPDATE jobs SET payload=?,version=?,last_seen=?,status='new',assessment=NULL,
                         cv_id=NULL,cv_file=NULL,pdf_sha=NULL,score=0,attempts=0,retry_after=NULL,detail=NULL WHERE id=?""",
                       (json_text(job), version, at, job_id))
        else:
            db.execute("UPDATE jobs SET last_seen=? WHERE id=?", (at, job_id))
    db.executemany("INSERT OR IGNORE INTO aliases VALUES (?,?)", [(key, job_id) for key in keys])
    return job_id
