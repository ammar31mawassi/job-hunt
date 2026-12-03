"""Read LinkedIn's own alert emails and deliver reviewed matches through Gmail."""

import email
import hashlib
import html
import imaplib
import json
import re
import smtplib
import ssl
from contextlib import suppress
from datetime import date
from email import policy
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import unquote, urlsplit

from bs4 import BeautifulSoup
from application_materials import transcript_request
from digest_mail import DeliveryUncertain
from hunt_sources import canonical
from job_report import experience_review_notes, job_report, review_questions
from screening import relevant_title, seniority_blocked

HIREME_SENDER = "agent@agent.hiremetech.com"
LINKEDIN_SENDER = "jobalerts-noreply@linkedin.com"


def credentials(cfg):
    path = Path(cfg.get("smtp_credentials", "/cv/private/mail-secrets/smtp.json"))
    token = json.loads(path.read_text(encoding="utf-8-sig"))
    if token["username"].casefold() != cfg["mail"]["sender"].casefold():
        raise ValueError("Configured sender differs from the authorized Gmail account")
    return token["username"], token["password"].replace(" ", "")


def linkedin_links(content, *, allow_senior_roles=False):
    anchors = []
    for link in BeautifulSoup(content, "html.parser").select("a[href]"):
        try:
            url = canonical(link["href"])
        except ValueError:
            continue
        if urlsplit(url).hostname == "www.linkedin.com":
            anchors.append((link, url))

    # The alert can wrap a whole card in one link and repeat that link on its title.
    # Identify where each card ends before reading its adjacent employer/location row.
    card_urls = {}
    for link, url in anchors:
        for node in (link, *link.parents):
            card_urls.setdefault(id(node), set()).add(url)

    result = {}
    for link, url in reversed(anchors):
        title_fields = list(link.stripped_strings)
        if not title_fields or len(card_urls[id(link)]) != 1:
            continue
        title = " ".join(title_fields)
        company = ""
        for card in (link, *link.parents):
            if len(card_urls[id(card)]) != 1 or card.name in {"body", "html", "[document]"}:
                break
            fields = list(card.stripped_strings)
            if not fields or fields[0] != title_fields[0]:
                continue
            for index, field in enumerate(fields[1:], 1):
                parts = re.split(r"\s+[·•]\s+", field, maxsplit=1)
                if len(parts) == 2 and all(parts):
                    title = " ".join(fields[:index])
                    company = parts[0]
                    break
            if company:
                break
        if not title or not relevant_title(title) or seniority_blocked(title, allow_senior_roles=allow_senior_roles):
            continue
        if url not in result or (company and not result[url]["company"]):
            result[url] = {"title": title, "company": company}
    return result


def alert_bodies(cfg, sender, *, subject_pattern=None):
    username, password = credentials(cfg)
    with imaplib.IMAP4_SSL("imap.gmail.com", ssl_context=ssl.create_default_context(), timeout=15) as mailbox:
        mailbox.login(username, password)
        if mailbox.select("INBOX", readonly=True)[0] != "OK":
            raise RuntimeError("Gmail inbox unavailable")
        query = f'"newer_than:{cfg["max_age_days"]}d from:{sender}"'
        status, data = mailbox.uid("SEARCH", "X-GM-RAW", query)
        if status != "OK":
            raise RuntimeError("Gmail alert query failed")
        for uid in reversed(data[0].split()[-50:]):
            status, response = mailbox.uid("FETCH", uid, "(BODY.PEEK[]<0.1500000>)")
            if status != "OK" or not response or not isinstance(response[0], tuple):
                continue
            message = email.message_from_bytes(response[0][1], policy=policy.default)
            if email.utils.parseaddr(str(message["From"]))[1].casefold() != sender:
                continue
            if subject_pattern and not re.search(subject_pattern, str(message["Subject"]), re.I):
                continue
            body = message.get_body(preferencelist=("html",))
            if body:
                yield body.get_content()


def linkedin_alerts(cfg):
    result = {}
    for body in alert_bodies(cfg, LINKEDIN_SENDER):
        for url, lead in linkedin_links(body, allow_senior_roles=cfg.get("allow_senior_roles", False)).items():
            if url not in result or (lead["company"] and not result[url]["company"]):
                result[url] = lead
    return result


def hireme_links(content, *, allow_senior_roles=False):
    result = {}
    for link in BeautifulSoup(content, "html.parser").select("a[href]"):
        try:
            target = urlsplit(link["href"])
            if (target.hostname or "").endswith(".awstrack.me") and target.path.startswith("/L0/"):
                target = urlsplit(unquote(target.path.split("/", 3)[2]))
        except ValueError:
            continue
        match = re.fullmatch(r"/(?:en-il/|he-il/)?job/([0-9]+)/?", target.path)
        if target.scheme != "https" or target.netloc not in {"hiremetech.com", "www.hiremetech.com"} or not match:
            continue
        title = link.get_text(" ", strip=True)
        if not relevant_title(title) or seniority_blocked(title, allow_senior_roles=allow_senior_roles):
            continue
        card = link.find_parent("td")
        fields = list(card.stripped_strings) if card else []
        if len(fields) >= 3 and re.fullmatch(r"\d{1,3}%", fields[1]) and title == fields[2]:
            url = f"https://hiremetech.com/en-il/job/{match[1]}"
            result[url] = {"title": title, "company": fields[0]}
    return result


def hireme_alerts(cfg):
    result = {}
    for body in alert_bodies(cfg, HIREME_SENDER, subject_pattern=r"\b\d+ new job match(?:es)? today\b"):
        for url, lead in hireme_links(body, allow_senior_roles=cfg.get("allow_senior_roles", False)).items():
            result.setdefault(url, lead)
    return result


def pdf_bytes(row, cv_output):
    filename = row["cv_file"] or ""
    if Path(filename).name != filename or not filename.endswith(".pdf") or chr(92) in filename:
        raise ValueError("Unexpected CV filename")
    with (cv_output / filename).open("rb") as file:
        raw = file.read(8_000_001)
    if not raw.startswith(b"%PDF-") or len(raw) > 8_000_000 or hashlib.sha256(raw).hexdigest() != row["pdf_sha"]:
        raise ValueError("Prepared CV does not match the validated PDF")
    return raw


def digest_message(mail, delivery_id, subject):
    msg = EmailMessage()
    msg["From"], msg["To"] = mail["sender"], mail["recipient"]
    msg["Subject"] = subject
    msg["Message-ID"] = f"<{delivery_id}@job-hunt.local>"
    msg["Date"] = email.utils.formatdate(localtime=True)
    return msg


def digest(picks, mail, delivery_id, *, profile=None, grade_sheets=None):
    role_count = f"{len(picks)} new {'match' if len(picks) == 1 else 'matches'}"
    requested = any(assessment.get("user_requested") for _, _, assessment, _ in picks)
    heading = "Application packets with CVs" if requested else "New jobs with CVs"
    subject = heading if requested else f"{role_count} with CVs"
    msg = digest_message(mail, delivery_id, f"Job Hunt · {subject}")
    text = [heading, "", "Requirement ratings use your verified evidence."]
    cards, attachments = [], []
    separate_grade_sheet = None
    esc = html.escape
    colors = {"Strong": "#166534", "Weak": "#92400e", "No verified evidence": "#475569"}
    for index, (row, job, assessment, raw) in enumerate(picks, 1):
        title = f"{job['title']} · {job['company']}"
        posted = job["posted"][:10] if job["posted"] else "Date unavailable"
        filename = f"{index:02d}-{row['cv_file']}"
        mode, grade_sheet = grade_sheets.get(row["id"], (None, None)) if grade_sheets else (None, None)
        attachment_notes = [f"Attached CV · {filename}"]
        if mode == "combined":
            filename = f"{Path(filename).stem}-with-Grade-Sheet.pdf"
            raw = grade_sheet
            attachment_notes = [f"Attached CV and grade sheet in one PDF · {filename}"]
        elif mode == "separate":
            separate_grade_sheet = grade_sheet
            attachment_notes.append("Attached grade sheet · Grade-Sheet.pdf")
        attachments.append((filename, raw))
        report = job_report(job, assessment, profile)
        text += ["", title, f"{job['location']} · {posted}", job["url"], "",
                 "Years of experience", *report["experience"], "", "Requirements"]
        points = []
        for number, (requirement, category, rating, proof) in enumerate(report["requirements"], 1):
            label = f"{category} · " if category else ""
            text += [f"{number}. {label}{requirement}", f"   {rating}" + (f" — {proof}" if proof else "")]
            support = f" <span style='color:#475569'>· {esc(proof)}</span>" if proof else ""
            points.append(f"""<li style="margin-bottom:10px">{esc(label + requirement)}<br>
              <strong style="color:{colors[rating]}">{esc(rating)}</strong>{support}</li>""")
        if not points:
            text.append("Not stated")
        notes = [*assessment.get("eligibility_notes", []), *(note for note, _ in experience_review_notes(assessment))]
        if assessment.get("user_requested"):
            requested_notes = ["Application packet prepared at your request."]
            if assessment["decision"] == "hold":
                requested_notes.append(assessment["why"])
                requested_notes.extend(f"Confirm before applying · {gap}" for gap in assessment.get("gaps", []))
            notes = requested_notes + notes
        if assessment.get("gpa_confirmed"):
            report["gpa"].append("The posting's GPA minimum is within your confirmed range.")
        if month := assessment.get("expected_graduation"):
            notes.insert(0, f"CV graduation plan · Expected {date.fromisoformat(month + '-01'):%B %Y}")
        text += ["", "GPA", *report["gpa"], *notes, "", "Final score for job", f"{assessment['score']}/100",
                 *attachment_notes]
        experience = "<br>".join(esc(line) for line in report["experience"])
        gpa_label = "<br>".join(esc(line) for line in report["gpa"])
        eligibility = "".join(f"<p style='color:#475569'>{esc(note)}</p>" for note in notes)
        requirements = (f"<ol style='padding-left:24px;line-height:1.5'>{''.join(points)}</ol>"
                        if points else "<p>Not stated</p>")
        attachment_label = "<br>".join(esc(note) for note in attachment_notes)
        cards.append(f"""<section style="border:1px solid #cbd5e1;border-radius:12px;padding:20px;margin:0 0 16px">
          <h2 style="margin:6px 0;font-size:20px">{esc(title)}</h2>
          <p style="margin:6px 0;color:#475569">{esc(job['location'])} · {esc(posted)}</p>
          <h3 style="margin:18px 0 4px;font-size:15px">Years of experience</h3>
          <p style="margin-top:0;line-height:1.5">{experience}</p>
          <h3 style="margin:18px 0 4px;font-size:15px">Requirements</h3>
          {requirements}
          <h3 style="margin:18px 0 4px;font-size:15px">GPA</h3>
          <p style="margin-top:0;line-height:1.5">{gpa_label}</p>
          {eligibility}
          <p style="background:#ecfeff;color:#155e75;border-radius:8px;padding:10px 12px">
            <strong>Final score for job · {assessment['score']}/100</strong></p>
          <p><a style="color:#075985;font-weight:700" href="{esc(job['url'], quote=True)}">Open job posting</a></p>
          <p style="margin-bottom:0;font-size:13px;color:#475569">{attachment_label}</p></section>""")
    msg.set_content("\n".join(text))
    msg.add_alternative(f"""<!doctype html><html lang="en"><body style="font-family:Arial,sans-serif;color:#0f172a">
      <main style="max-width:680px;margin:auto;padding:18px"><h1 style="font-size:28px">{heading}</h1>
      <p style="color:#475569">Requirement ratings use your verified evidence.</p>
      {''.join(cards)}</main></body></html>""", subtype="html")
    if separate_grade_sheet is not None:
        attachments.append(("Grade-Sheet.pdf", separate_grade_sheet))
    for filename, raw in attachments:
        msg.add_attachment(raw, maintype="application", subtype="pdf", filename=filename)
    return msg


def review_digest(picks, mail, delivery_id):
    count = f"{len(picks)} {'job needs' if len(picks) == 1 else 'jobs need'} your review"
    msg = digest_message(mail, delivery_id, f"Job Hunt · {count}")
    opening = "Check the requirement or evidence below before deciding whether to pursue the job."
    text, cards = ["Jobs for your review", "", opening], []
    esc = html.escape
    for row, job, assessment in picks:
        title = f"{job['title']} · {job['company']}"
        location = job["location"] or "Location unavailable"
        date_label = job["posted"][:10] or "Date unavailable"
        details = f"{location} · {date_label} · Job Hunt #{row['id']}"
        command = f"job-hunt -Prepare {row['id']}"
        reason = assessment["why"]
        score = f"Fit score · {assessment['score']}/100"
        expected = assessment.get("expected_graduation")
        plan = f"Graduation plan · {date.fromisoformat(expected + '-01'):%B %Y}" if expected else ""
        material_note = ""
        if mode := transcript_request(job["description"]):
            if mode == "combined":
                material_note = "The posting asks for your CV and grade sheet in one PDF."
            else:
                material_note = "The posting asks for a grade sheet with your application."
        report = job_report(job, assessment)
        if assessment.get("gpa_confirmed"):
            report["gpa"].append("The posting's GPA minimum is within your confirmed range.")
        questions = review_questions(assessment)
        text += ["", title, details, job["url"], score, reason, "", "What to confirm"]
        points = []
        for number, (question, excerpt) in enumerate(questions, 1):
            text.append(f"{number}. {question}")
            if excerpt:
                text.append(f"   Posting requirement · {excerpt}")
            detail = f"<br><span style='color:#475569'>{esc(excerpt)}</span>" if excerpt else ""
            points.append(f"<li style='margin-bottom:8px'>{esc(question)}{detail}</li>")
        text += ["", "Years of experience", *report["experience"], "", "GPA", *report["gpa"]]
        if plan:
            text.append(plan)
        if material_note:
            text.append(material_note)
        text += ["", "To request an application packet, run in PowerShell", command]
        experience = "<br>".join(esc(line) for line in report["experience"])
        grades = "<br>".join(esc(line) for line in report["gpa"])
        cards.append(f"""<section style="border:1px solid #cbd5e1;border-radius:12px;padding:20px;margin-bottom:16px">
          <h2 style="font-size:20px;margin:0">{esc(title)}</h2>
          <p style="color:#475569">{esc(details)}</p><p><strong>{esc(score)}</strong><br>{esc(reason)}</p>
          <h3 style="font-size:16px">What to confirm</h3><ol style="padding-left:22px">{''.join(points)}</ol>
          <p><strong>Years of experience</strong><br>{experience}</p><p><strong>GPA</strong><br>{grades}</p>
          {f'<p>{esc(plan)}</p>' if plan else ''}
          {f'<p>{esc(material_note)}</p>' if material_note else ''}
          <p><a href="{esc(job['url'], quote=True)}">Open job posting</a></p>
          <p>To request an application packet, run in PowerShell<br><code>{command}</code></p></section>""")
    msg.set_content("\n".join(text))
    msg.add_alternative(f"""<!doctype html><html lang="en"><body style="font-family:Arial,sans-serif;color:#0f172a">
      <main style="max-width:680px;margin:auto;padding:18px"><h1>Jobs for your review</h1><p>{opening}</p>
      {''.join(cards)}</main></body></html>""", subtype="html")
    return msg


def deliver(msg, cfg):
    username, password = credentials(cfg)
    server = smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ssl.create_default_context(), timeout=40)
    try:
        server.login(username, password)
        try:
            refused = server.send_message(msg)
            if refused:
                raise smtplib.SMTPRecipientsRefused(refused)
        except (smtplib.SMTPDataError, smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused):
            raise
        except (OSError, smtplib.SMTPException) as exc:
            raise DeliveryUncertain("Gmail acceptance is unknown") from exc
    finally:
        with suppress(OSError, smtplib.SMTPException):
            server.close()
    return msg["Message-ID"]
