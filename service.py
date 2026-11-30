"""Local service for n8n and the PowerShell command."""

import json
import logging
import os
import secrets
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Header, HTTPException

from pipeline import advance, doctor, recent_job_cutoff, scan, settings, utc_after
from storage import database, job_keys, json_text, now, role_key, suppress

LOG = logging.getLogger("job-hunt")
LOCK = threading.Lock()
POOL = ThreadPoolExecutor(max_workers=1)
STAGES = {"scan": scan, "process": advance}


def authorize(x_hunt_token: str | None = Header(default=None)):
    token = os.environ["HUNT_TOKEN"]
    if not x_hunt_token or not secrets.compare_digest(token, x_hunt_token):
        raise HTTPException(401, "Invalid local workflow token")


def execute(run_id, stage):
    try:
        value = STAGES[stage]()
    except Exception as error:
        LOG.exception("Job hunt %s run %s failed", stage, run_id)
        value = {"error": type(error).__name__}
    finally:
        with database() as db:
            db.execute("UPDATE runs SET finished=?,result=? WHERE id=?", (now(), json_text(value), run_id))


@asynccontextmanager
async def lifespan(_):
    with database() as db:
        db.execute("UPDATE runs SET finished=?,result=? WHERE finished IS NULL",
                   (now(), json_text({"error": "Worker restarted"})))
        db.execute("UPDATE deliveries SET status='uncertain',detail='Worker restarted during send' WHERE status='sending'")
        for row in db.execute("SELECT id,assessment FROM jobs WHERE status='reserved'").fetchall():
            job = json.loads(row["assessment"])["job"]
            suppress(db, [*job_keys(job), role_key(job)], "Interrupted delivery reservation")
        db.execute("UPDATE jobs SET status='uncertain' WHERE status='reserved'")
    yield


app = FastAPI(title="Job Hunt", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/run/{stage}", status_code=202, dependencies=[Depends(authorize)])
def submit(stage: str):
    if stage not in STAGES:
        raise HTTPException(404, "Unknown stage")
    with LOCK:
        with database() as db:
            existing = db.execute("SELECT id FROM runs WHERE stage=? AND finished IS NULL", (stage,)).fetchone()
            if existing:
                return {"status": "already queued", "run": existing["id"]}
            run = db.execute("INSERT INTO runs(stage,started) VALUES (?,?)", (stage, now())).lastrowid
        POOL.submit(execute, run, stage)
    return {"status": "accepted", "run": run}


@app.get("/doctor", dependencies=[Depends(authorize)])
def check():
    try:
        return doctor()
    except Exception as error:
        LOG.exception("Configuration check failed")
        raise HTTPException(503, f"Configuration check failed ({type(error).__name__}). See hunter logs.") from error


@app.get("/status", dependencies=[Depends(authorize)])
def status():
    cfg, _ = settings()
    with database() as db:
        runs = {}
        for stage in STAGES:
            row = db.execute("SELECT * FROM runs WHERE stage=? ORDER BY id DESC LIMIT 1", (stage,)).fetchone()
            if row:
                runs[stage] = {**dict(row), "result": json.loads(row["result"] or "null")}
        sources = [{**dict(row), "result": json.loads(row["result"])}
                   for row in db.execute("SELECT * FROM sources ORDER BY id")]
        jobs = []
        for row in db.execute("""SELECT * FROM jobs WHERE status NOT IN ('duplicate','dismissed')
                                 ORDER BY CASE status WHEN 'ready' THEN 0 WHEN 'sent' THEN 1
                                 WHEN 'uncertain' THEN 2 WHEN 'cv' THEN 3 WHEN 'qualified' THEN 4 ELSE 5 END,
                                 score DESC, id DESC LIMIT 30"""):
            job = json.loads(row["payload"])
            verdict = json.loads(row["assessment"])["result"] if row["assessment"] else {}
            jobs.append({k: row[k] for k in ("id", "score", "status", "cv_file", "detail", "retry_after", "last_seen")}
                        | {k: job[k] for k in ("title", "company", "url", "location", "posted", "source")}
                        | {k: verdict[k] for k in ("matches", "gaps", "tracks", "expected_graduation",
                                                   "eligibility_notes") if k in verdict})
        cutoff = recent_job_cutoff()
        queue_counts = dict(db.execute("""SELECT status, count(*) FROM jobs
                                         WHERE status IN ('new','hold','unverified','qualified','cv','ready')
                                         AND (status='cv' OR last_seen>=?) GROUP BY status""", (cutoff,)))
        active_matches = [dict(row) for row in db.execute("""
            SELECT json_extract(payload,'$.company') AS company, json_extract(payload,'$.title') AS title,
                   score, status
            FROM jobs WHERE status IN ('ready','cv','qualified') AND (status='cv' OR last_seen>=?)
            ORDER BY CASE status WHEN 'ready' THEN 0 WHEN 'cv' THEN 1 ELSE 2 END, score DESC, id
            LIMIT 3
        """, (cutoff,))]
        hireme_unreadable = [dict(row) for row in db.execute("""
            SELECT title, company, url, last_error AS reason FROM leads
            WHERE resolved IS NULL AND last_error IS NOT NULL AND seen>=?
            AND url GLOB 'https://hiremetech.com/en-il/job/*'
            ORDER BY checked DESC, rowid
        """, (utc_after(days=-cfg["max_age_days"]),))]
        review_notices_sent = db.execute("""SELECT count(*) FROM review_notices JOIN deliveries
                                             ON deliveries.id=review_notices.delivery_id WHERE status='sent'""").fetchone()[0]
        last_sent_by_kind = dict(db.execute("SELECT kind,max(created) FROM deliveries WHERE status='sent' GROUP BY kind"))
        return {"busy": any(not r["finished"] for r in runs.values()), "email_enabled": cfg["send_email"],
                "review_email_enabled": cfg["send_email"] and cfg["send_review_email"],
                "review_notices_sent": review_notices_sent, "last_sent_by_kind": last_sent_by_kind,
                "runs": runs, "sources": sources,
                "counts": dict(db.execute("SELECT status,count(*) FROM jobs GROUP BY status")), "jobs": jobs,
                "queue_counts": queue_counts, "active_matches": active_matches,
                "hireme_unreadable": hireme_unreadable,
                "deliveries": [dict(r) for r in db.execute("SELECT * FROM deliveries ORDER BY created DESC LIMIT 10")],
                "linkedin_leads": dict(db.execute("""SELECT CASE WHEN resolved IS NULL THEN 'unresolved' ELSE 'resolved' END,
                                                     count(*) FROM leads
                                                     WHERE url GLOB 'https://www.linkedin.com/jobs/view/*' GROUP BY 1"""))}


@app.post("/jobs/{job_id}/dismiss", dependencies=[Depends(authorize)])
def dismiss(job_id: int):
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT payload,mail_id FROM jobs WHERE id=?", (job_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Unknown job")
        job = json.loads(row["payload"])
        suppress(db, [*job_keys(job), role_key(job)], "Dismissed locally")
        if not row["mail_id"]:
            db.execute("UPDATE jobs SET status='dismissed' WHERE id=?", (job_id,))
    return {"status": "recorded"}
