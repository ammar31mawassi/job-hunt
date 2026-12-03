"""Prepare the posting facts and reviewed evidence shown in a match email."""

import re
import unicodedata
from html import unescape

from screening import ACADEMIC_TIME, DEGREE, IN_PROGRESS, NO_EXPERIENCE, TENURE, qualifications, remaining_semesters, tools

GPA = re.compile(r"\b(?:gpa|grade[ -]point average|grade average|average grade|academic average)\b|"
                 r"ממוצע (?:ציונים|של\s*\d|\d)|ממוצע\s*(?:≥|>=)", re.I)
WORK = re.compile(r"\bexperience\b|\b(?:working|developing|programming|testing)\s+(?:in|as|with)\b|ני?סיון", re.I)
DURATION = re.compile(r"\b\d+\s*(?:\+\s*)?(?:[-–‑]\s*\d+\s*)?(?:years?|yrs?|months?)\b|"
                      r"\b(?:one|two|three|four|five|six|seven|eight|nine|ten|zero) (?:years?|months?)\b|"
                      r"\d+\s*(?:שנ(?:ים|ות)|חודשים)|שנתיים|שנה אחת", re.I)
EXPERIENCE_DURATION = re.compile(r"\b(?:years?|yrs?|months?)\s+(?:of\s+)?(?:[a-z-]+\s+){0,3}experience\b|"
                                 r"\bexperience\s*(?::|of|at least)\s*\d|"
                                 r"(?:שנ(?:ים|ות)|חודשים)\s+ני?סיון|ני?סיון של (?:לפחות\s+)?\d", re.I)
PROCEDURE = re.compile(r"^these tools must not be used|\b(?:may|might) be required to obtain "
                       r"(?:export |government )?(?:licen[sc]|approval)", re.I)
EXPLICIT_MANDATORY = re.compile(r"\b(?:must|required|mandatory|requires)\b|חובה", re.I)
ALTERNATIVES = re.compile(r"\b(?:at least )?one (?:of|programming language)\b", re.I)
TYPES = {"required": "Required", "preferred": "Preferred", "unspecified": ""}


def wording_key(text):
    return " ".join(unicodedata.normalize("NFKC", unescape(text)).casefold().split())


def posting_facts(items):
    years, unquantified, gpa = [], [], []
    for item in items:
        text = item["text"]
        if GPA.search(text):
            gpa.append(item)
        if not WORK.search(text):
            continue
        has_duration = DURATION.search(text) and (not ACADEMIC_TIME.search(text) or EXPERIENCE_DURATION.search(text))
        if has_duration or NO_EXPERIENCE.search(text):
            years.append(item)
        elif TENURE.search(text):
            unquantified.append(item)
    return years, unquantified, gpa


def requirement_rating(text, matched, profile):
    if not matched:
        named = tools(text)
        skills = [skill for skill in profile.get("skills", []) if named.intersection(tools(skill))]
        if skills:
            return "Weak", "Related verified skills · " + ", ".join(skills)
        if DEGREE.search(text) and IN_PROGRESS.search(text):
            for education in profile.get("education", []):
                detail = education.get("detail", "")
                subject = re.search(r"\bin (.+?)(?:\s+[-–—]\s+|$)", detail, re.I)
                if subject and IN_PROGRESS.search(detail) and wording_key(subject[1]) in wording_key(text):
                    return "Weak", detail
        return "No verified evidence", ""
    proof = matched["evidence"]
    required, supported = tools(text), tools(proof)
    alternative_met = ALTERNATIVES.search(text) and required.intersection(supported)
    compound = len(required) == 1 and re.search(r"\band\b|\bplus\b|[,&/]", text, re.I)
    covers_named = alternative_met or (required and required <= supported and not compound)
    if EXPERIENCE_DURATION.search(text) or (DURATION.search(text) and TENURE.search(text)):
        covers_named = False
    return ("Strong" if covers_named else "Weak"), proof


def job_report(job, assessment, profile=None):
    items = {}
    for item in qualifications(unescape(job.get("description", "")), minimum_length=2,
                               mandatory_pattern=EXPLICIT_MANDATORY):
        text = item["text"]
        if not any(char.isalnum() for char in text) or PROCEDURE.search(text):
            continue
        key = wording_key(text)
        if key not in items or items[key]["type"] == "unspecified":
            items[key] = item
    years, unquantified, gpa = posting_facts(items.values())
    named = {key: item for key, item in items.items() if item["type"] != "unspecified"}
    matches = {wording_key(m["requirement"]): m for m in assessment.get("matches", [])}
    gaps = {wording_key(g) for g in assessment.get("gaps", [])}
    if not named:
        named = {key: item for key, item in items.items() if key in matches or key in gaps}
    # Explicit experience and GPA statements can appear above the qualifications section.
    for item in [*years, *unquantified, *gpa]:
        named.setdefault(wording_key(item["text"]), item)
    requirements = []
    for key, item in named.items():
        rating, proof = requirement_rating(item["text"], matches.get(key), profile or {})
        requirements.append((item["text"], TYPES[item["type"]], rating, proof))

    def facts(rows):
        return [f"{TYPES[item['type']]} · {item['text']}" if TYPES[item["type"]] else item["text"] for item in rows]

    experience = facts(years)
    if not experience:
        experience = ["Not stated"]
    experience.extend(facts(unquantified))
    return {"experience": experience, "gpa": facts(gpa) or ["Not stated"], "requirements": requirements}


def experience_review_notes(assessment):
    for review in assessment.get("experience_review", []):
        boundary = "more than" if review["strict"] else "at least"
        question = (f"Confirm whether the employer will consider this project. The posting asks for {boundary} "
                    f"{review['required_years']:g} years of experience. Your profile lists {review['candidate_years']:g}. "
                    f"Verified project evidence — {review['evidence']}")
        yield question, review["requirement"]


def review_questions(assessment):
    questions = []
    for gap in dict.fromkeys(assessment.get("gaps", [])):
        if GPA.search(gap):
            question = "Check your transcript against the stated GPA cutoff."
        elif remaining_semesters(gap) is not None:
            question = "Check whether your remaining semesters fit the posting."
        elif re.search(r"\bavailability\b|(?:days|hours) per week|זמינות", gap, re.I):
            question = "Confirm you can work the stated schedule."
        elif TENURE.search(gap):
            question = "Confirm what experience the employer accepts."
        elif tools(gap):
            question = "Check whether your coursework or projects demonstrate this skill."
        else:
            question = "Check whether you meet this requirement."
        questions.append((question, gap))
    for note in assessment.get("eligibility_notes", []):
        questions.append((note, ""))
    questions.extend(experience_review_notes(assessment))
    if assessment["why"] == "No usable qualification evidence":
        questions.append(("Open the posting to check which qualifications are mandatory.", ""))
    if assessment["why"] == "Insufficient evidence for the target track":
        questions.append(("Check whether your projects or coursework cover the required skills.", ""))
    if not questions:
        questions.append(("Check whether the role accepts applicants with no professional experience and whether you meet its mandatory conditions.", ""))
    return questions
