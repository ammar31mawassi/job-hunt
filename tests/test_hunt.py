import hashlib
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import fitz
from bs4 import BeautifulSoup
from fastapi import HTTPException
from application_materials import transcript_request
from digest_mail import DeliveryUncertain
from extract import CVError
from hunt_mail import digest, hireme_links, linkedin_links, pdf_bytes
from hunt_sources import (PostingClosed, PostingIncomplete, Web, canonical, comeet_posting, description,
                          greenhouse_posting, reconcile_posting_text, record, search_linkedin_snapshot,
                          structured, workday_posting)
from job_report import job_report, review_questions
from local_models import magnitude_config, magnitude_json
from pipeline import defer_verification, evaluate_job, import_hireme, send_ready, send_review_notices, verify
from screening import assess, completed_degree_blocker, confirmed_gpa_clause, education_review, initial_gate, model_items, qualifications, required_tenure, work_location
from service import prepare
from secret_hunter import cards
from storage import company_key, database, is_suppressed, job_keys, json_text, now, role_key, suppress, upsert_job


def labeled_pdf(*labels):
    with fitz.open() as pdf:
        for label in labels:
            pdf.new_page().insert_text((72, 72), label)
        return pdf.tobytes()


class ScreeningTests(unittest.TestCase):
    def test_qwen4_only_reviews_eligible_borderline_decisions(self):
        condition = "Availability for three days per week is required."
        job = record("board", "Junior Backend Software Engineer", "Violet Labs", "https://example.org/jobs/1",
                     f"Requirements\nKnowledge of Python.\n{condition}", "Haifa")
        cfg = {"minimum_fit": 50, "minimum_review_fit": 45, "preferred_tracks": ["Backend and full-stack engineering"]}
        profile = {"skills": ["Python"], "education": []}
        catalog = {"projects": []}
        condition_id = next(item["id"] for item in model_items(job["description"]) if item["text"] == condition)

        def assess_with(analysis_blockers=(), critic_blockers=(), uncertain=(), referee_blockers=(), failure=False,
                        posting=job, settings=cfg):
            reviewer = Mock(return_value={"level": "entry", "blocker_ids": list(analysis_blockers),
                                          "uncertain_ids": list(uncertain), "matches": []})
            critic = Mock(return_value={"level": "entry", "blocker_ids": list(critic_blockers),
                                        "uncertain_ids": [], "rejected_match_ids": []})
            referee = Mock(return_value={"level": "entry", "blocker_ids": list(referee_blockers),
                                         "uncertain_ids": [], "rejected_match_ids": []},
                           side_effect=CVError("Unavailable") if failure else None)
            return assess(posting, settings, profile, catalog, reviewer, critic, second_look=referee), referee

        result, referee = assess_with(analysis_blockers=[condition_id])
        self.assertEqual(result["decision"], "hold")
        self.assertGreaterEqual(result["score"], cfg["minimum_review_fit"])
        self.assertIn(condition, result["gaps"])
        self.assertEqual(result["second_look"], {"status": "completed", "first_decision": "reject", "qwen4_decision": "hold"})
        referee.assert_called_once()
        self.assertIn("first_round_critic", referee.call_args.args[1])

        result, referee = assess_with(uncertain=[condition_id], referee_blockers=[condition_id])
        self.assertEqual(result["decision"], "hold")
        self.assertEqual(result["second_look"]["qwen4_decision"], "reject")
        self.assertIn(condition, result["gaps"])

        result, referee = assess_with(uncertain=[condition_id], failure=True)
        self.assertEqual(result["decision"], "hold")
        self.assertEqual(result["second_look"], {"status": "unavailable"})
        self.assertIn(condition, result["gaps"])

        for case, expected in (
            ({}, "pass"),
            ({"analysis_blockers": [condition_id], "critic_blockers": [condition_id]}, "reject"),
            ({"uncertain": [condition_id], "settings": dict(cfg, minimum_review_fit=100)}, "hold"),
            ({"posting": dict(job, description=job["description"] + "\n2+ years of professional experience.")}, "reject"),
        ):
            with self.subTest(case=case):
                result, referee = assess_with(**case)
                self.assertEqual(result["decision"], expected)
                referee.assert_not_called()

    def test_grade_sheet_is_requested_only_by_application_document_instructions(self):
        cases = (
            ("Please include your academic transcript along with your resume in a single PDF file.", "combined"),
            ("Please attach your CV and grade sheet. Upload both in one PDF.", "combined"),
            ("The academic transcript must be merged with the CV.", "combined"),
            ("יש לצרף קורות חיים וגיליון ציונים בקובץ אחד.", "combined"),
            ("Required application documents:\nCV\nAcademic transcript", "separate"),
            ("Upload your grade sheet separately from your CV.", "separate"),
            ("CVs must be sent along with Grade sheet.", "separate"),
            ("Please upload the grade sheet in one PDF.", "separate"),
            ("Applicants should have a GPA of at least 85.", None),
            ("Do not upload a transcript with your application.", None),
            ("Your academic transcript may be requested at a later stage.", None),
        )
        for body, expected in cases:
            with self.subTest(body=body):
                self.assertEqual(transcript_request(body), expected)

    def test_experience_and_preference(self):
        for body in (
            "Requirements\n1+ years of professional experience",
            "Basic qualifications\nTwo years of software experience",
            "Qualifications\n2–3 years developing backend services",
            "דרישות\nניסיון של שנתיים בפיתוח תוכנה",
            "דרישות:\nניסיון קודם בתעשייה - חובה",
        ):
            with self.subTest(body=body):
                self.assertTrue(required_tenure(qualifications(body)))
        for body in (
            "Required qualifications\n0–2 years of experience",
            "Minimum qualifications\nNo professional experience required",
            "Basic Qualifications\nKnowledge of Python\nPreferred Qualifications\n2 years of work experience",
            "Requirements\nAt least 2 years remaining until graduation",
            "דרישות\nשנתיים ניסיון - יתרון",
            "Qualifications\nExperience with coursework or personal projects",
        ):
            with self.subTest(body=body):
                self.assertIsNone(required_tenure(qualifications(body)))

    def test_experience_gate_uses_minimum_range_and_candidate_gap(self):
        for clause, years, gap, allowed in (
            ("0–1 years of professional experience", 0, 0, True),
            ("1–2 years of professional experience", 0, None, True),
            ("12 months of professional experience", 0, None, True),
            ("More than 1 year of professional experience", 0, None, False),
            ("1.5 years of professional experience", 0, None, False),
            ("1 year of experience\n2+ years of backend experience", 0, None, False),
            ("ניסיון של שנתיים בפיתוח תוכנה", 0, None, False),
            ("ניסיון של שנה אחת בפיתוח תוכנה", 0, None, True),
            ("ניסיון של שנה בפיתוח תוכנה", 0, 0, False),
            ("לפחות שנת ניסיון בפיתוח תוכנה", 0, 0, False),
            ("At least 1 year", 0, None, True),
            ("Commitment to a 2-year contract", 0, 0, True),
            ("At least 3 years of professional experience preferred", 0, 0, True),
            ("Professional experience in the industry is required", 5, None, False),
            ("7+ years of professional experience", 5, None, True),
            ("7 years of professional experience", 5, 1, False),
            ("7 years of professional experience", 7, 0, True),
            ("8 years of professional experience", 5, 3, True),
        ):
            with self.subTest(clause=clause, years=years, gap=gap):
                job = record("board", "Software Engineer", "Violet Labs", "https://example.org/jobs/1",
                             "We build useful software for customers. " * 10 + "\nRequirements\n" + clause, "Haifa")
                cfg = {"max_age_days": 14, "professional_experience_years": years, "max_project_experience_gap_years": gap}
                self.assertEqual(initial_gate(job, cfg, []), None if allowed else "Requires prior professional experience")
        self.assertIsNone(initial_gate(dict(job, title="Senior Software Engineer"), dict(cfg, allow_senior_roles=True), []))
        self.assertEqual(initial_gate(dict(job, title="Software Engineering Manager"), dict(cfg, allow_senior_roles=True), []),
                         "Senior or management title")

    def test_experience_shortlist_uses_confirmed_project_proofs_and_preserves_other_gates(self):
        profile = {"skills": ["Python", "Kubernetes"], "education": []}
        evidence = "Built a Python backend API with authentication, integration tests, and a production-style deployment."
        catalog = {"projects": [{"id": "project", "approved": True, "limits": "Personal project", "contribution": "Author",
                                 "bullets": [{"id": "project.1", "text": evidence, "sources": ["server.py"]}]}]}
        cfg = {"minimum_fit": 50, "preferred_tracks": ["Backend and full-stack engineering"]}
        job = record("board", "Junior Backend Software Engineer", "Violet Labs", "https://example.org/jobs/1",
                     "Requirements\n1 year of professional experience developing backend APIs in Python.\nKnowledge of Python.", "Haifa")

        def reviewer(_, payload, schema):
            rid = payload["experience_ids_for_project_review"][0]
            return {"level": "experienced", "blocker_ids": [rid], "uncertain_ids": [], "matches": [],
                    "experience_matches": [{"rid": rid, "eid": "project.1"}]}

        def critic(_, payload, schema):
            if "comparisons" in payload:
                self.assertTrue(all(" years " not in proof["work"] for proof in payload["comparisons"]))
                return {"strong_experience_ids": [proof["id"] for proof in payload["comparisons"]]}
            return {"level": "experienced", "blocker_ids": [], "uncertain_ids": [], "rejected_match_ids": []}

        zero = assess(job, cfg, profile, catalog, reviewer, critic)
        self.assertEqual(zero["why"], "Shortlisted for review with strong project evidence")
        self.assertEqual(zero["decision"], "hold")
        self.assertEqual(zero["experience_review"][0]["candidate_years"], 0)
        self.assertGreaterEqual(zero["score"], 45)
        self.assertEqual(zero["experience_review"][0]["evidence"], evidence)
        self.assertIn(evidence, review_questions(zero)[0][0])
        self.assertNotIn("1 year", " ".join(item["requirement"] for item in zero["matches"]))

        seven = dict(job, title="Backend Software Engineer", description=job["description"].replace("1 year", "7 years"))
        five = assess(seven, dict(cfg, professional_experience_years=5), profile, catalog, reviewer, critic)
        self.assertEqual(five["decision"], "hold")
        self.assertEqual(five["experience_review"][0]["required_years"], 7)
        self.assertEqual(five["experience_review"][0]["candidate_years"], 5)

        def reject_proof(*args):
            return dict(critic(*args), strong_experience_ids=[])

        missing_tool = dict(job, description=job["description"].replace("APIs in Python", "APIs in Python and Kubernetes"))
        for result in (assess(job, cfg, profile, catalog, reviewer, reject_proof),
                       assess(job, cfg, profile, {"projects": []}, reviewer, critic),
                       assess(missing_tool, cfg, profile, catalog, reviewer, critic)):
            self.assertEqual(result["why"], "Experience gap lacks strong project evidence")

        def clearance_blocker(*args):
            _, payload, _ = args
            result = critic(*args)
            if "blocker_ids" in result:
                result["blocker_ids"].append(next(r["id"] for r in payload["requirements"] if "security clearance" in r["text"]))
            return result

        clearance = dict(job, description=job["description"] + "\nActive security clearance is mandatory.")
        blocked = assess(clearance, cfg, profile, catalog, reviewer, clearance_blocker)
        self.assertEqual(blocked["decision"], "reject")
        self.assertNotIn("experience_review", blocked)

    def test_confirmed_gpa_accepts_inclusive_cutoffs_on_the_100_point_scale(self):
        for text in ("GPA of 80 or above.", "Minimum GPA: 75/100.", "A GPA of 80.", "ממוצע ציונים של 80 ומעלה"):
            with self.subTest(text=text):
                self.assertEqual(confirmed_gpa_clause(text, 80), ("", True))
        for text in ("GPA above 80", "GPA of 80.5", "Minimum GPA of 3.0 out of 4.0", "GPA of 3.0"):
            with self.subTest(text=text):
                self.assertEqual(confirmed_gpa_clause(text, 80), (text, False))
        compound = "GPA of at least 80 and availability for 3 days per week."
        self.assertEqual(confirmed_gpa_clause(compound, 80), ("availability for 3 days per week.", True))

    def test_confirmed_gpa_removes_only_the_grade_from_screening(self):
        job = record("board", "Software Engineering Intern", "Violet Labs", "https://example.org/jobs/1",
                     "Requirements\nKnowledge of Python.\n"
                     "B.Sc. student in Computer Science with at least 3 semesters remaining and a GPA of 80 or above.", "Haifa")
        cfg = {"graduation_by_semesters": {"2": "2034-09", "3": "2035-01"}, "minimum_fit": 50,
               "preferred_tracks": ["General software and systems engineering"], "confirmed_gpa_floor": 80,
               "professional_experience_years": 0}
        profile = {"skills": ["Python"], "education": [{"title": "B.Sc.", "detail": "B.Sc. in Computer Science - In progress"}]}
        base = {"level": "entry", "blocker_ids": [], "uncertain_ids": []}
        def reviewer(_, payload, schema):
            self.assertEqual(payload["candidate_professional_years"], 0)
            self.assertTrue(any("3 semesters" in item["text"] for item in payload["requirements"]))
            return dict(base, matches=[])
        def critic(_, payload, schema):
            return dict(base, rejected_match_ids=[])
        passed = assess(job, cfg, profile, {"projects": []}, reviewer, critic)
        self.assertTrue(passed["gpa_confirmed"])
        self.assertEqual(passed["decision"], "pass")
        self.assertEqual(passed["expected_graduation"], "2035-01")
        strict = dict(job, description=job["description"].replace("80 or above", "85 or above"))
        held = assess(strict, cfg, profile, {"projects": []}, reviewer, critic)
        self.assertEqual(held["decision"], "hold")
        self.assertTrue(any("85" in gap for gap in held["gaps"]))

    def test_date_geography_and_employer(self):
        job = record("board", "Backend Software Intern", "Violet Labs", "https://example.org/jobs/1",
                     "Qualifications\n" + "Working knowledge of Python and REST API concepts. " * 10,
                     "Tel Aviv", "2026-11-16")
        cfg = {"max_age_days": 14, "allow_worldwide_remote": False}
        now = datetime(2026, 11, 19, tzinfo=timezone.utc)
        self.assertIsNone(initial_gate(job, cfg, [], now=now))
        self.assertEqual(initial_gate(job, cfg, ["violet labs"], now=now), "Employer excluded")
        self.assertEqual(initial_gate(dict(job, location="Chicago, IL"), cfg, [], now=now),
                         "Israel work location is unconfirmed")
        self.assertIn("older", initial_gate(dict(job, posted="2026-09-01"), cfg, [], now=now))
        self.assertEqual(initial_gate(dict(job, title="Senior Backend Software Intern"), cfg, [], now=now),
                         "Senior or management title")

    def test_critic_can_veto_an_overlooked_requirement(self):
        job = record("board", "Software Intern", "Violet Labs", "https://example.org/jobs/1",
                     "Qualifications\nGood Python knowledge\nAt least two years remaining until graduation", "Haifa")
        cfg = {"preferred_tracks": ["General software and systems engineering"], "minimum_fit": 50}
        profile = {"skills": ["Python"], "education": [], "availability": "Immediate"}
        called = []

        def reviewer(_, payload, schema):
            called.append("reviewer")
            self.assertTrue(schema["additionalProperties"] is False)
            return {"level": "entry", "blocker_ids": [], "uncertain_ids": [], "matches": []}

        def critic(_, payload, schema):
            called.append("critic")
            self.assertEqual(payload["proposal"]["matches"], [{"rid": "R1", "eid": "skill.1"}])
            return {"level": "entry", "blocker_ids": ["R2"], "uncertain_ids": [], "rejected_match_ids": []}

        result = assess(job, cfg, profile, {"projects": []}, reviewer, critic)
        self.assertEqual(called, ["reviewer", "critic"])
        self.assertEqual(result["decision"], "reject")
        self.assertIn("At least two years remaining until graduation", result["gaps"])

    def test_tool_familiarity_is_a_confirmation_not_professional_tenure(self):
        condition = "Experience using AI-assisted development tools, such as a coding assistant."
        job = record("board", "Software Intern", "Violet Labs", "https://example.org/jobs/1",
                     "Qualifications\nKnowledge of Python.\n" + condition, "Haifa")
        cfg = {"preferred_tracks": ["General software and systems engineering"], "minimum_fit": 50}
        profile = {"skills": ["Python"], "education": []}
        base = {"level": "entry", "blocker_ids": ["R2"], "uncertain_ids": []}
        result = assess(job, cfg, profile, {"projects": []}, lambda *_: dict(base, matches=[]),
                        lambda *_: dict(base, rejected_match_ids=[]))
        self.assertEqual(result["decision"], "hold")
        self.assertEqual(result["gaps"], [condition])

    def test_workday_labels_and_conditional_legal_boilerplate(self):
        body = ("Skills You Bring\nTechnical Skill - SQL\nPhysical Demands\n"
                "Applicants for these positions may be limited by country of origin where required by law.")
        result = model_items(body)
        self.assertEqual([item["text"] for item in result], ["Technical Skill - SQL"])
        self.assertEqual(result[0]["type"], "required")

    def test_verified_literal_skill_corrects_wrong_model_mapping(self):
        job = record("board", "Software Intern", "Violet Labs", "https://example.org/jobs/1",
                     "Qualifications\nTechnical Skill - SQL", "Haifa")
        cfg = {"preferred_tracks": ["General software and systems engineering"], "minimum_fit": 50}
        profile = {"skills": ["Python", "SQL"], "education": [], "availability": "Immediate"}

        def reviewer(_, payload, schema):
            return {"level": "entry", "blocker_ids": [], "uncertain_ids": [],
                    "matches": [{"rid": "R1", "eid": "skill.1"}]}

        def critic(_, payload, schema):
            self.assertEqual(payload["proposal"]["matches"], [{"rid": "R1", "eid": "skill.2"}])
            return {"level": "entry", "blocker_ids": [], "uncertain_ids": [], "rejected_match_ids": ["R1"]}

        result = assess(job, cfg, profile, {"projects": []}, reviewer, critic)
        self.assertEqual(result["decision"], "pass")
        self.assertEqual(result["matches"][0]["evidence"], "SQL")

    def test_completed_degree_is_required_even_with_zero_years(self):
        profile = {"education": [{"detail": "B.Sc. Computer Science – In progress"}]}
        job = {"description": "Requirements\nB.Sc. in Computer Science or a related field.\n0–2 years of experience."}
        self.assertIn("B.Sc.", completed_degree_blocker(job, profile))
        for statement in ("B.Sc. student in Computer Science", "Currently pursuing a bachelor's degree",
                          "Bachelor's degree or equivalent practical experience"):
            with self.subTest(statement=statement):
                self.assertIsNone(completed_degree_blocker({"description": f"Required qualifications\n{statement}"}, profile))

    def test_linux_os_is_grounded_in_verified_linux_skill(self):
        job = record("board", "Software Intern", "Violet Labs", "https://example.org/jobs/1",
                     "Qualifications\nKnowledge of Linux OS.", "Haifa")
        cfg = {"preferred_tracks": ["General software and systems engineering"], "minimum_fit": 50}
        profile = {"skills": ["Linux"], "education": [], "availability": "Immediate"}
        base = {"level": "entry", "blocker_ids": [], "uncertain_ids": []}
        result = assess(job, cfg, profile, {"projects": []}, lambda *_: dict(base, matches=[]),
                        lambda *_: dict(base, rejected_match_ids=["R1"]))
        self.assertEqual(result["decision"], "pass")
        self.assertEqual(result["matches"][0]["evidence"], "Linux")

    def test_semester_selection_keeps_the_minimum_acceptable_plan(self):
        cfg = {"graduation_by_semesters": {"2": "2034-09", "3": "2035-01"}}
        profile = {"education": [{"detail": "B.Sc. in Computer Science - In progress"}]}
        for wording, expected in (("2–3 semesters remaining", (2, "2034-09")),
                                  ("at least 3 semesters remaining", (3, "2035-01")),
                                  ("at least 1.5 years remaining", (3, "2035-01")),
                                  ("לפחות שלושה סמסטרים לסיום התואר", (3, "2035-01")),
                                  ("at least 4 semesters remaining", None)):
            with self.subTest(wording=wording):
                job = {"title": "Software Engineering Intern", "description": "Qualifications\n" + wording}
                gap, _, _, plan = education_review(job, cfg, profile)
                self.assertEqual(plan, expected)
                self.assertEqual(bool(gap), expected is None)

    def test_remote_from_israel_and_foreign_restrictions(self):
        cfg = {"allow_worldwide_remote": True, "allow_unspecified_remote": True}
        job = {"location": "Remote", "url": "https://example.org/co/tel-aviv/jobs/1"}
        self.assertEqual(work_location(job, cfg), "israel")
        self.assertEqual(work_location(dict(job, url="https://example.org/jobs/1"), cfg), "remote_unconfirmed")
        self.assertEqual(work_location(dict(job, location="Remote worldwide"), cfg), "worldwide")
        self.assertIsNone(work_location(dict(job, location="Remote, United States"), cfg))
        self.assertIsNone(work_location(dict(job, description="Applicants must be based in the UK."), cfg))

    def test_company_history_is_not_candidate_tenure(self):
        text = "Violet Labs builds on more than 25 years of experience developing platforms.\nQualifications\nPython"
        self.assertIsNone(required_tenure(qualifications(text)))
        self.assertIn("1+ years", required_tenure(qualifications(text + "\n1+ years of professional experience")))

    def test_degree_flexibility_requires_other_evidence_without_claiming_graduation(self):
        cfg = {"graduation_by_semesters": {"2": "2034-09", "3": "2035-01"}, "consider_completed_bachelors": True,
               "allow_worldwide_remote": False, "preferred_tracks": ["General software and systems engineering"],
               "minimum_fit": 50}
        profile = {"skills": ["Python"], "education": [{"title": "Fictional University",
                   "detail": "B.Sc. in Computer Science - In progress", "dates": "2030--Expected Sep 2034"}]}
        job = record("source", "Junior Software Engineer", "Violet Labs", "https://example.org/jobs/1",
                     "Requirements\nB.Sc. in Computer Science.\nKnowledge of Python.", "Haifa")
        review = {"level": "entry", "blocker_ids": ["R1"], "uncertain_ids": []}
        result = assess(job, cfg, profile, {"projects": []}, lambda *_: dict(review, matches=[]),
                        lambda *_: dict(review, rejected_match_ids=[]))
        self.assertEqual(result["decision"], "pass")
        self.assertIn("still in progress", result["eligibility_notes"][0])
        self.assertEqual(result["expected_graduation"], "2034-09")
        extra = dict(job, description=job["description"] + "\nKnowledge of Kubernetes.")
        result = assess(extra, cfg, profile, {"projects": []}, lambda *_: dict(review, matches=[]),
                        lambda *_: dict(review, rejected_match_ids=[]))
        self.assertEqual(result["decision"], "hold")
        degree = dict(job, description=job["description"] + "\n2+ years of professional software experience.")
        self.assertFalse(education_review(degree, cfg, profile)[2])


class SourceTests(unittest.TestCase):
    def test_secret_hunter_collects_public_cards_without_following_roles_or_senior_jobs(self):
        page = """
            <a href="/jobs/role/student-software"><span>Student Software Engineer</span><span>Category</span></a>
            <a href="/jobs/ABc123/junior-software-engineer?lang=en"><span>Junior Software Engineer</span><span>Cover</span></a>
            <a href="/jobs/Senior999"><span>Senior Software Engineer</span><span>Cover</span></a>
            <a href="https://example.org/jobs/foreign"><span>Software Intern</span><span>Other</span></a>
        """
        self.assertEqual(dict(cards(page)), {"https://secrethunter.io/jobs/ABc123/junior-software-engineer":
                                             {"title": "Junior Software Engineer", "company": "Cover"}})

    def test_cover_official_posting_uses_role_and_location_from_the_job_block(self):
        url = "https://www.cover.co.il/careers/junior-software-engineer/"
        page = BeautifulSoup("""
            <script type="application/ld+json">{"@graph":[{"@type":"WebPage","datePublished":"2026-11-24"}]}</script>
            <main><section class="apply_coloumn"><div class="apply_main"><div class="apply_left">
              <div class="apply_box"><h2>Junior Software Engineer</h2><ul><li>פתח תקווה</li><li>Full time</li></ul></div>
            </div><div class="apply_right"><h2>Requirements</h2><p>Knowledge of Python.</p></div></div>
            <a href="https://www.comeet.com/jobs/cover/1.00A/junior-software-engineer/6A.577">Apply</a></section>
            <aside>Related position requires ten years of experience.</aside></main>
        """, "html.parser")
        with patch("hunt_sources.Web.html", return_value=(page, url)):
            job = structured(Web(), "cover-careers", url)
        self.assertEqual((job["title"], job["company"], job["location"], job["posted"]),
                         ("Junior Software Engineer", "Cover", "פתח תקווה", "2026-11-24"))
        self.assertEqual(job["description"], "Requirements\nKnowledge of Python.")

    def test_magnitude_retries_invalid_json_and_restricts_local_endpoint(self):
        schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}
        replies = iter([{"choices": [{"message": {"content": '{"ok":"yes"}'}}]},
                        {"choices": [{"message": {"content": '{"ok":true}'}}]}])
        with patch.dict("local_models.os.environ", MAGNITUDE_MODEL="local-model",
                        MAGNITUDE_URL="http://magnitude:10100/inference/v1"), \
                patch("local_models.magnitude_request", side_effect=replies) as read:
            self.assertEqual(magnitude_json("Check", {"posting": "Fictional"}, schema), {"ok": True})
            self.assertEqual(read.call_count, 2)
            self.assertEqual(read.call_args.args, ("POST", "/chat/completions"))
        with patch.dict("local_models.os.environ", MAGNITUDE_MODEL="local-model",
                        MAGNITUDE_URL="https://public.example.org/inference/v1"), self.assertRaises(ValueError):
            magnitude_config()

    def test_misrotech_uses_the_quoted_posting_and_detects_removed_jobs(self):
        url = "https://misrotech.com/en/jobs/123-software-intern"
        schema = {"@type": "JobPosting", "title": "Software Intern", "description": "Generated tag: Kubernetes required.",
                  "hiringOrganization": {"name": "Violet Labs"}}
        page = BeautifulSoup(f"""
            <script type="application/ld+json">{json.dumps(schema)}</script>
            <main><h1>Software Intern</h1><section><h2>Role requirements</h2><p>Kubernetes required.</p></section>
            <div class="d-body"><div class="job-desc"><h3>Requirements</h3><p>Working knowledge of Python.</p></div></div>
            <a href="https://example.org/jobs/intern">Apply now</a></main>
        """, "html.parser")
        closed = BeautifulSoup("<main><h1>Software Intern</h1><p>This job no longer appears on Violet Labs's careers site, so it was removed here.</p></main>", "html.parser")
        with patch("hunt_sources.Web.html", side_effect=[(page, url), (closed, url)]):
            job = structured(Web(), "misrotech", url)
            self.assertEqual(job["description"], "Requirements\nWorking knowledge of Python.")
            self.assertEqual(job["url"], "https://example.org/jobs/intern")
            with self.assertRaises(PostingClosed):
                structured(Web(), "misrotech", url, expected=job)

    def test_verification_prefers_employer_and_honors_a_closed_job_heading(self):
        official = "https://example.org/jobs/intern"
        mirror = "https://misrotech.com/en/jobs/123-software-intern"
        body = "Requirements\n" + "Working knowledge of Python on testing and integration tasks.\n" * 9
        prior = record("misrotech", "Software Intern", "Violet Labs", official, body, "Haifa", listing_url=mirror)
        current = dict(prior, description=body + "At least one year of relevant work experience.")
        with patch("pipeline.structured", return_value=current) as reader, patch("pipeline.public_url"):
            self.assertEqual(verify(Web(), prior)["description"], current["description"])
            self.assertEqual(reader.call_args.args[2], official)
        closed = BeautifulSoup("<h2>We are not accepting new applications for this role at this time.</h2>", "html.parser")
        with patch("hunt_sources.Web.html", return_value=(closed, official)) as reader:
            with self.assertRaises(PostingClosed):
                verify(Web(), prior)
            reader.assert_called_once_with(official)

    def test_requirement_headings_and_parenthetical_examples(self):
        text = ("What we’re looking for\nStrong programming fundamentals in at least one language (e.g. Python, Java).\n"
                "Preferred Attributes\nAt least 2 years of API deployment experience.\n"
                "Posting Statement\nA general statement about the company.")
        parsed = qualifications(text)
        self.assertEqual(parsed[0]["type"], "required")
        self.assertIn("(e.g. Python, Java)", parsed[0]["text"])
        self.assertEqual(parsed[1]["type"], "preferred")
        self.assertIsNone(required_tenure(parsed))
        self.assertEqual(parsed[2]["type"], "unspecified")
        mixed = qualifications("Qualifications\n2+ years of QA experience; backend or frontend development is a bonus.")
        self.assertEqual([item["type"] for item in mixed], ["required", "preferred"])
        self.assertIn("2+ years", required_tenure(mixed))

    def test_structured_reader_preserves_visible_eligibility_and_grade_sheet_instructions(self):
        url = "https://example.org/careers/software-intern"
        body = "We build software and help new engineers learn from the team. " * 8
        schema = {"@type": "JobPosting", "title": "Software Intern", "description": body,
                  "hiringOrganization": {"name": "Violet Labs"},
                  "jobLocation": {"address": {"addressLocality": "Haifa", "addressCountry": "IL"}}}
        page = BeautifulSoup(f"""
            <script type="application/ld+json">{json.dumps(schema)}</script>
            <main><h1>Software Intern</h1><p>{body}</p><h2>What you'll bring</h2>
            <ul><li>A GPA of at least 90 from your university.</li><li>Currently pursuing an MSc degree.</li></ul>
            <h2>How to apply</h2><form><p>Attach your CV and grade sheet in one PDF.</p><input type="file"></form>
            <aside><h2>Requirements</h2><p>Ten years of professional experience in this unrelated role.</p></aside>
            <h2>Similar jobs</h2><h3>Requirements</h3><p>Ten years of professional experience in a different role.</p>
            </main>""", "html.parser")
        with patch("hunt_sources.Web.html", return_value=(page, url)) as fetch, patch("pipeline.public_url"):
            job = structured(Web(), "board", url)
            verify(Web(), job)
            fetch.assert_called_once_with(url)
        self.assertIn("GPA of at least 90", job["description"])
        self.assertIn("Currently pursuing an MSc degree", job["description"])
        self.assertEqual(transcript_request(job["description"]), "combined")
        self.assertNotIn("Ten years", job["description"])

    def test_conflicting_grade_sheet_directions_are_not_silently_merged(self):
        primary = "Requirements\nExperience with Python and Linux.\nPlease attach CV and grade sheet in one PDF."
        visible = "Requirements\nExperience with Python and Linux.\nUpload your grade sheet separately from your CV."
        with self.assertRaises(PostingIncomplete):
            reconcile_posting_text(primary, visible)

    def test_second_read_classifies_shared_criteria_and_preserves_unlabelled_facts(self):
        clause = "Knowledge of Python for testing."
        visible = f"GPA of 85 or higher.\nRequirements\n{clause}"
        result = reconcile_posting_text(clause, visible)
        items = qualifications(result)
        self.assertTrue(any(item["text"] == "GPA of 85 or higher." and item["type"] == "unspecified" for item in items))
        self.assertTrue(any(item["text"] == clause and item["type"] == "required" for item in items))
        with self.assertRaises(PostingIncomplete):
            reconcile_posting_text(f"Preferred qualifications\n{clause}", visible)

    def test_employer_page_fallback_reads_exact_embedded_comeet_job(self):
        url = "https://example.org/careers/software-intern"
        job = record("board", "Software Intern", "Violet Labs", url, "")
        page = BeautifulSoup("""
            <h1>Violet Labs Careers</h1>
            <div><h2 class="comeet-position-name">Software Intern</h2>
            <div class="comeet-position-info"><h4>Requirements</h4><p>Knowledge of Python.</p></div></div>
            <div><h2 class="comeet-position-name">Another position</h2>
            <div class="comeet-position-info"><h4>Requirements</h4><p>GPA 99 required.</p></div></div>
        """, "html.parser")
        with patch("hunt_sources.Web.html", return_value=(page, url)):
            current = structured(Web(), "board", url, expected=job)
        self.assertEqual(current["description"], "Requirements\nKnowledge of Python.")

    def test_drushim_job_content_preserves_visible_hebrew_requirements(self):
        url = "https://www.drushim.co.il/job/123/abc/"
        company_text = "הצטרפות לצוות הפיתוח ועבודה על מערכות תוכנה. " * 10
        schema = {"@type": "JobPosting", "title": "Junior QA Tester", "description": company_text,
                  "hiringOrganization": {"name": "Violet Labs"}}
        page = BeautifulSoup(f"""
            <script type="application/ld+json">{json.dumps(schema)}</script>
            <main><article><h1>Junior QA Tester</h1></article>
            <section class="job-content-section-module__box"><h2>תיאור משרה</h2><p>{company_text}</p></section>
            <section class="job-content-section-module__box"><h2>דרישות התפקיד</h2>
            <p>ניסיון של שנתיים בבדיקות ידניות - חובה.</p></section>
            <h2>משרות דומות ומומלצות בשבילך</h2><p>GPA 99 required.</p></main>
        """, "html.parser")
        with patch("hunt_sources.Web.html", return_value=(page, url)):
            job = structured(Web(), "drushim-junior", url)
        self.assertIn("ניסיון של שנתיים", required_tenure(qualifications(job["description"])))
        self.assertNotIn("GPA 99", job["description"])

    def test_readable_preview_and_long_unqualified_copy_remain_unverified(self):
        url = "https://hiremetech.com/en-il/job/123"
        body = "Join our team and help us make products for customers. " * 15
        with patch("hunt_sources.Web.html") as fetch, patch("pipeline.public_url"):
            with self.assertRaises(PostingIncomplete):
                structured(Web(), "hireme-alerts", url)
            fetch.assert_not_called()
            job = record("board", "Software Intern", "Violet Labs", "https://example.org/jobs/1", body, "Israel", direct=True)
            with self.assertRaises(PostingIncomplete):
                verify(Web(), job)
            with self.assertRaises(PostingClosed):
                verify(Web(), dict(job, description=body + "This job is no longer available."))

    def test_cato_uses_exact_greenhouse_id_for_custom_careers_urls(self):
        url = "https://www.catonetworks.com/careers/careers-post/123?gh_jid=123"
        job = record("catalog", "Software Intern", "Cato Networks", url, "", listing_url=url)
        body = "<h2>Requirements</h2>" + "<p>Working knowledge of Python for software testing.</p>" * 10
        response = {"id": 123, "title": "Software Intern", "company_name": "Cato Networks", "absolute_url": url,
                    "location": {"name": "Haifa"}, "content": body}
        with patch("hunt_sources.Web.json", return_value=response) as get, patch("pipeline.public_url"):
            self.assertIn("Working knowledge of Python", verify(Web(), job)["description"])
            get.assert_called_once_with("https://boards-api.greenhouse.io/v1/boards/catonetworks/jobs/123")
        self.assertIn("greenhouse:123", job_keys(job))
        with self.assertRaises(ValueError):
            greenhouse_posting(Web(), dict(job, url=url.replace("gh_jid=123", "gh_jid=234")))

    def test_samsung_official_name_matches_and_preserves_the_original_exclusion(self):
        url = "https://www.comeet.com/jobs/samsung/D4.005/software-intern/BA.012"
        body = "Requirements\n" + "Working knowledge of Python for software testing.\n" * 10
        prior = record("catalog", "Software Intern", "Samsung Electronics", url, body, "Haifa")
        current = dict(prior, company="Samsung Research and Development Center Israel")
        with patch("pipeline.structured", return_value=current), patch("pipeline.public_url"):
            verified = verify(Web(), prior)
        self.assertEqual(verified["company"], current["company"])
        self.assertEqual(initial_gate(verified, {"max_age_days": 14}, ["samsung electronics"]), "Employer excluded")

    def test_comeet_uses_public_structured_job_and_confirms_id(self):
        url = "https://www.comeet.com/jobs/violet/A1.002/software-intern/BA.012"
        posting = {"uid": "BA.012", "is_internal": False, "name": "Software Intern", "company_name": "Violet Labs",
                   "location": {"name": "Haifa", "country": "IL"},
                   "custom_fields": {"details": [{"name": "Requirements", "value": "<ul><li>Python</li></ul>"}]}}
        page = BeautifulSoup(f"<script>\nPOSITION_DATA = {json.dumps(posting)};</script>", "html.parser")
        result = comeet_posting(page, url, "catalog")
        self.assertEqual(result["description"], "Requirements\nPython")
        self.assertEqual(result["location"], "Haifa, Israel")
        with self.assertRaises(ValueError):
            comeet_posting(page, url.replace("BA.012", "CA.014"), "catalog")

    def test_greenhouse_decodes_requirements_from_public_detail(self):
        url = "https://job-boards.greenhouse.io/violet/jobs/123"
        job = record("catalog", "Software Intern", "Violet Labs", url, "", listing_url=url)
        response = {"id": 123, "title": "Software Intern", "company_name": "Violet Labs", "absolute_url": url,
                    "location": {"name": "Haifa"}, "content": "&lt;h3&gt;Requirements&lt;/h3&gt;&lt;p&gt;Python&lt;/p&gt;"}
        with patch("hunt_sources.Web.json", return_value=response) as get:
            from hunt_sources import Web
            result = greenhouse_posting(Web(), job)
        get.assert_called_once_with("https://boards-api.greenhouse.io/v1/boards/violet/jobs/123")
        self.assertEqual(result["description"], "Requirements\nPython")

    def test_preserve_inline_html(self):
        self.assertEqual(description("<h3>Requirements</h3><ul><li>1+ <b>years</b> of experience</li></ul>"),
                         "Requirements\n1+ years of experience")

    def test_aliases(self):
        self.assertEqual(company_key("Riverside.fm"), company_key("Riverside"))
        self.assertEqual(canonical("https://amazon.jobs/en/jobs/1234/test?utm_source=mirror"),
                         "https://www.amazon.jobs/en/jobs/1234")
        self.assertEqual(canonical("https://www.linkedin.com/comm/jobs/view/123456?trk=mail"),
                         "https://www.linkedin.com/jobs/view/123456")
        self.assertEqual(canonical("https://example.org/jobs?id=4&ref=mirror"), "https://example.org/jobs?id=4")
        workday = {"url": "https://violet.wd5.myworkdayjobs.com/en-US/External/job/Haifa/Software-Intern_12345"}
        self.assertIn("workday:violet:12345", job_keys(workday))
        with self.assertRaises(ValueError):
            canonical("https://example.org:9000/jobs")

    def test_alerts_are_leads_and_ignore_senior(self):
        content = """
            <table><tr><td><a href="https://www.linkedin.com/comm/jobs/view/123/">Software Intern</a>
            <p>Violet Labs · Haifa</p></td></tr></table>
            <a href="https://www.linkedin.com/comm/jobs/view/456/">Senior Software Engineer</a>
            <a href="https://unrelated.example/jobs/1">Junior Software Engineer</a>
        """
        self.assertEqual(linkedin_links(content), {"https://www.linkedin.com/jobs/view/123":
                                                  {"title": "Software Intern", "company": "Violet Labs"}})

    def test_alert_card_reads_company_from_the_next_row(self):
        content = """
            <table><tr><td><a href="https://www.linkedin.com/comm/jobs/view/123/?trk=mail">
              <table><tbody><tr><td><a href="https://www.linkedin.com/jobs/view/software-intern-123">
                Software Intern</a></td></tr>
              <tr><td>Violet Labs&nbsp;·&nbsp;Haifa (Hybrid)</td></tr></tbody></table></a>
            </td></tr><tr><td><a href="https://www.linkedin.com/jobs/view/234">Junior QA Engineer</a></td></tr>
            </table>
        """
        self.assertEqual(linkedin_links(content), {
            "https://www.linkedin.com/jobs/view/123": {"title": "Software Intern", "company": "Violet Labs"},
            "https://www.linkedin.com/jobs/view/234": {"title": "Junior QA Engineer", "company": ""},
        })

    def test_catalog_resolves_and_rechecks_using_the_alert_job_id(self):
        alert = "https://www.linkedin.com/jobs/view/123"
        today = datetime.now(timezone.utc)
        posting = {"source": "linkedin", "external_id": "123", "public_slug": "software-intern-violet-labs",
                   "title": "Software Intern", "company": "Violet Labs", "location": "Haifa",
                   "countries": ["il"], "description": "Requirements\nPython and Linux\n" * 15,
                   "posted_at": today.isoformat(), "last_seen_at": today.isoformat()}
        other = dict(posting, external_id="999", public_slug="another-violet-labs-job")
        preview = dict(posting, description="Experience with")
        replies = [{"data": [other, preview]}, {"data": posting}, {"data": posting},
                   {"data": dict(posting, closed_at=today.isoformat())}]
        with patch("hunt_sources.Web.json", side_effect=replies) as read, patch("pipeline.public_url"):
            web = Web()
            job = search_linkedin_snapshot(web, alert, posting["title"], posting["company"])
            self.assertEqual(job["url"], alert)
            self.assertEqual(job["listing_url"], "https://freehire.me/api/v1/jobs/software-intern-violet-labs")
            self.assertIn("Python and Linux", job["description"])
            self.assertEqual(read.call_args_list[1].args, (job["listing_url"],))
            self.assertIn("Python and Linux", verify(web, job)["description"])
            with self.assertRaises(PostingClosed):
                verify(web, job)
            self.assertEqual(read.call_args.args, (job["listing_url"],))

    def test_hireme_uses_the_job_link_and_discards_tracking_and_other_actions(self):
        content = """
            <table><tr><td>Violet Labs <span>88%</span><div>
                <a href="https://example.r.eu-west-1.awstrack.me/L0/https:%2F%2Fhiremetech.com%2Fhe-il%2Fjob%2F123%3Futm_source=email/1/opaque/hash">Junior Software Engineer</a>
            </div><div>Haifa</div><a href="https://hiremetech.com/en-il/job/123?tailor=1">Tailor my CV for this job</a>
            <a href="https://hiremetech.com/en-il/job/123">APPLY NOW</a></td></tr>
            <tr><td>Wrong employer <span>99%</span><a href="https://hiremetech.com.example.org/job/456">Software Intern</a></td></tr>
            <tr><td>Wrong employer <span>99%</span><a href="https://hiremetech.com/en-il/unsubscribe">Software Intern</a></td></tr></table>
        """
        self.assertEqual(hireme_links(content), {"https://hiremetech.com/en-il/job/123":
                                                {"title": "Junior Software Engineer", "company": "Violet Labs"}})

    def test_workday_rechecks_official_posting_state(self):
        job = record("mirror", "Software Intern", "Violet Labs",
                     "https://violet.wd5.myworkdayjobs.com/en-US/External/job/Haifa/Software-Intern_R12345",
                     "Full requirements", "Haifa", posted="2026-11-19")
        expected = "https://violet.wd5.myworkdayjobs.com/wday/cxs/violet/External/job/Haifa/Software-Intern_R12345"
        case = self

        class Workday:
            def allowed(self, url):
                case.assertEqual(url, expected)

            def json(self, url):
                case.assertEqual(url, expected)
                return {"jobPostingInfo": {"posted": True, "canApply": self.open, "title": "Software Intern",
                                          "jobDescription": "<p>Basic qualifications</p><p>Python</p>"}}

        web = Workday()
        web.open = True
        self.assertEqual(workday_posting(web, job)["description"], "Basic qualifications\nPython")
        web.open = False
        with self.assertRaises(PostingClosed):
            workday_posting(web, job)


class JobReportTests(unittest.TestCase):
    def test_published_facts_and_requirement_strength(self):
        job = {"description": ("Minimum qualifications\n0–2 years of experience.\n"
                               "At least two years remaining until graduation.\n"
                               "Knowledge of Python.\nExperience with Java and SQL.\n"
                               "Git\nPreferred qualifications\nGPA of at least 85.")}
        assessment = {"matches": [{"requirement": "Knowledge of Python.", "evidence": "Verified Python skill"},
                                  {"requirement": "Experience with Java and SQL.", "evidence": "Implemented Java tools."}]}
        result = job_report(job, assessment)
        self.assertEqual(result["experience"], ["Required · 0–2 years of experience."])
        self.assertEqual(result["gpa"], ["Preferred · GPA of at least 85."])
        ratings = {item[0]: item[2] for item in result["requirements"]}
        self.assertEqual(ratings["Knowledge of Python."], "Strong")
        self.assertEqual(ratings["Experience with Java and SQL."], "Weak")
        self.assertEqual(ratings["Git"], "No verified evidence")

    def test_unquantified_experience_and_missing_gpa(self):
        job = {"description": "Requirements\nPrior professional experience in web development.\nSubmit a transcript."}
        result = job_report(job, {})
        self.assertEqual(result["experience"], ["Not stated", "Required · Prior professional experience in web development."])
        self.assertEqual(result["gpa"], ["Not stated"])

    def test_hebrew_experience_and_gpa(self):
        job = {"description": "דרישות\nללא ניסיון קודם\nממוצע ציונים 85 ומעלה"}
        result = job_report(job, {})
        self.assertEqual(result["experience"], ["Required · ללא ניסיון קודם"])
        self.assertEqual(result["gpa"], ["Required · ממוצע ציונים 85 ומעלה"])

    def test_approved_profile_shows_partial_evidence(self):
        job = {"description": ("Qualifications\nB.Sc. student in Computer Science with two semesters remaining.\n"
                               "Expert knowledge of Linux and kernel development.")}
        profile = {"skills": ["Linux"], "education": [{"detail": "B.Sc. in Computer Science - In progress"}]}
        result = job_report(job, {}, profile)
        self.assertEqual([row[2:] for row in result["requirements"]],
                         [("Weak", "B.Sc. in Computer Science - In progress"),
                          ("Weak", "Related verified skills · Linux")])


class PersistenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.patch = patch("storage.STATE", Path(self.temp.name))
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.job = record("board", "Software Intern", "Violet Labs", "https://example.org/jobs/1",
                          "Requirements\nPython", "Israel", direct=True)

    def test_hireme_links_the_employer_posting_and_keeps_unreadable_leads(self):
        resolved = "https://hiremetech.com/en-il/job/123"
        unreadable = "https://hiremetech.com/en-il/job/456"
        alerts = {resolved: {"title": "Software Intern", "company": "Violet Labs"},
                  unreadable: {"title": "Software Intern", "company": "Other Labs"}}
        with patch("pipeline.hireme_alerts", return_value=alerts), patch("pipeline.structured", side_effect=ValueError), \
                patch("pipeline.freehire_records", return_value=[]), patch.dict("pipeline.os.environ", FIRECRAWL_API_KEY=""):
            summary, links = import_hireme({"max_age_days": 14}, Web(), [self.job], now())
        self.assertEqual(links, {self.job["url"]: [resolved]})
        self.assertEqual(summary["matched_to_posting"], 1)
        self.assertEqual([row["url"] for row in summary["unreadable"]], [unreadable])
        with database() as db:
            row = db.execute("SELECT checked,last_error FROM leads WHERE url=?", (unreadable,)).fetchone()
            self.assertTrue(row["checked"])
            self.assertIn("no verified match elsewhere", row["last_error"])

    def test_repeated_verification_failures_are_parked_until_posting_changes(self):
        with database() as db:
            job_id = upsert_job(db, self.job, now())
            for _ in range(3):
                row = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
                defer_verification(db, row, ValueError("Page has no unique posting title"), "version")
            self.assertEqual(db.execute("SELECT status FROM jobs WHERE id=?", (job_id,)).fetchone()[0], "unverified")
            upsert_job(db, dict(self.job, description="Requirements\nLinux"), "2026-11-22T15:00:00+00:00")
            self.assertEqual(db.execute("SELECT status FROM jobs WHERE id=?", (job_id,)).fetchone()[0], "new")

    def test_incomplete_direct_snapshot_blocks_delivery_of_previously_prepared_cv(self):
        root = self.add_ready_job()
        job = dict(self.job, description="We work together on software for customers. " * 20)
        with database() as db:
            db.execute("UPDATE jobs SET assessment=?", (json_text({"job": job, "result": {"score": 80}}),))
        cfg = {"send_email": True, "max_age_days": 14, "mail_batch_size": 5}
        with patch("pipeline.CV_ROOT", root), patch("pipeline.deliver") as send:
            self.assertEqual(send_ready(cfg, [], None), "no verified new matches")
            send.assert_not_called()
        with database() as db:
            row = db.execute("SELECT status,detail,cv_file FROM jobs").fetchone()
            self.assertEqual(row["status"], "unverified")
            self.assertIn("Incomplete posting", row["detail"])
            self.assertIsNone(row["cv_file"])

    def test_authoritative_snapshot_keeps_assessment_and_adds_aliases(self):
        mirror = dict(self.job, source="goozali", direct=False, listing_url="https://jobs.goozali.com/jobs/1",
                      description="Mirror content")
        with database() as db:
            job_id = upsert_job(db, self.job, "2026-11-19T10:00:00+00:00")
            db.execute("UPDATE jobs SET status='ready',cv_id='fake' WHERE id=?", (job_id,))
            upsert_job(db, self.job, "2026-11-19T11:00:00+00:00")
            self.assertEqual(upsert_job(db, mirror, "2026-11-19T11:00:00+00:00"), job_id)
            row = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            self.assertEqual((row["status"], row["cv_id"]), ("ready", "fake"))
            self.assertEqual(json.loads(row["payload"]), self.job)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM aliases").fetchone()[0], 2)

    def test_new_text_requeues_but_delivered_role_remains_suppressed(self):
        with database() as db:
            job_id = upsert_job(db, self.job, "2026-11-19T10:00:00+00:00")
            db.execute("UPDATE jobs SET status='ready',cv_id='fake' WHERE id=?", (job_id,))
            upsert_job(db, dict(self.job, description="New posting content"), "2026-11-19T11:00:00+00:00")
            row = db.execute("SELECT status,cv_id FROM jobs WHERE id=?", (job_id,)).fetchone()
            self.assertEqual(tuple(row), ("new", None))
            suppress(db, [*job_keys(self.job), role_key(self.job)], "sent")
        with database() as db:
            self.assertTrue(is_suppressed(db, dict(self.job, url="https://example.net/jobs/copy")))
            self.assertFalse(is_suppressed(db, dict(self.job, url="https://example.net/jobs/2", title="AI Intern")))

    def test_email_contains_only_verified_pdf_and_escaped_content(self):
        content = b"%PDF-test bytes"
        file = Path(self.temp.name) / "resume.pdf"
        file.write_bytes(content)
        row = {"cv_file": file.name, "pdf_sha": hashlib.sha256(content).hexdigest()}
        raw = pdf_bytes(row, file.parent)
        job = dict(self.job, description="Requirements\nHandle <b> tags safely.\nKnowledge of Python.\nGPA 85 or above")
        score = {"score": 75, "matches": [{"requirement": "Knowledge of Python.", "evidence": "Python"}], "gaps": []}
        msg = digest([(row, job, score, raw)],
                     {"sender": "sender@example.com", "recipient": "recipient@example.com"}, "sample")
        self.assertEqual(next(msg.iter_attachments()).get_payload(decode=True), content)
        rich = msg.get_body(("html",)).get_content()
        plain = msg.get_body(("plain",)).get_content()
        self.assertIn("Handle &lt;b&gt; tags safely.", rich)
        self.assertIn("<ol ", rich)
        self.assertIn("Years of experience\nNot stated", plain)
        self.assertIn("Strong — Python", plain)
        self.assertIn("GPA\nRequired · GPA 85 or above", plain)
        self.assertIn("Final score for job\n75/100", plain)
        with self.assertRaises(ValueError):
            pdf_bytes(dict(row, pdf_sha="incorrect"), file.parent)

    def add_ready_job(self):
        self.job["description"] = "Required qualifications\n" + "Solid knowledge of Python and automation. " * 12
        root = Path(self.temp.name)
        (root / "output").mkdir()
        file = root / "output" / "resume.pdf"
        content = b"%PDF-test bytes"
        file.write_bytes(content)
        value = {"job": self.job, "result": {"score": 70, "matches": [], "gaps": []}}
        with database() as db:
            job_id = upsert_job(db, self.job, now())
            db.execute("""UPDATE jobs SET status='ready', assessment=?, cv_file=?, pdf_sha=? WHERE id=?""",
                       (json_text(value), file.name, hashlib.sha256(content).hexdigest(), job_id))
        return root

    def test_success_is_delivered_once(self):
        root = self.add_ready_job()
        cfg = {"send_email": True, "max_age_days": 14, "mail_batch_size": 5, "allow_worldwide_remote": False,
               "mail": {"sender": "sender@example.com", "recipient": "recipient@example.com"}}
        with patch("pipeline.CV_ROOT", root), patch("pipeline.STATE", root), patch("pipeline.deliver") as send:
            send.return_value = "<fixture@job-hunt.local>"
            self.assertEqual(send_ready(cfg, [], None), "sent")
            self.assertEqual(send_ready(cfg, [], None), "no verified new matches")
            send.assert_called_once()
        with database() as db:
            self.assertTrue(is_suppressed(db, self.job))
            self.assertEqual(db.execute("SELECT status FROM deliveries").fetchone()[0], "sent")

    def test_ambiguous_acceptance_is_never_replayed(self):
        root = self.add_ready_job()
        cfg = {"send_email": True, "max_age_days": 14, "mail_batch_size": 5, "allow_worldwide_remote": False,
               "mail": {"sender": "sender@example.com", "recipient": "recipient@example.com"}}
        with patch("pipeline.CV_ROOT", root), patch("pipeline.STATE", root), patch("pipeline.deliver") as send:
            send.side_effect = DeliveryUncertain()
            self.assertEqual(send_ready(cfg, [], None), "uncertain")
            self.assertEqual(send_ready(cfg, [], None), "no verified new matches")
            send.assert_called_once()
        with database() as db:
            self.assertTrue(is_suppressed(db, self.job))

    def test_review_notice_requests_gpa_once_and_leaves_job_eligible_for_future_match_email(self):
        root = self.add_ready_job()
        gap = "B.Sc. student with at least 3 semesters remaining and a GPA of 80 or above."
        job = dict(self.job, description=self.job["description"] + "\n" + gap)
        reviewed = {"job": job, "result": {"score": 85, "why": "Entry level or a mandatory condition needs review",
                                          "gaps": [gap], "expected_graduation": "2028-01"}}
        with database() as db:
            job_id = db.execute("SELECT id FROM jobs").fetchone()[0]
            db.execute("UPDATE jobs SET status='hold',assessment=?,score=85 WHERE id=?", (json_text(reviewed), job_id))
        cfg = {"send_email": True, "send_review_email": True, "max_age_days": 14, "mail_batch_size": 5,
               "mail": {"sender": "sender@example.com", "recipient": "recipient@example.com"}}
        with patch("pipeline.CV_ROOT", root), patch("pipeline.STATE", root), patch("pipeline.deliver") as send:
            send.return_value = "<fixture@job-hunt.local>"
            self.assertEqual(send_review_notices(cfg, [], None), {"status": "sent", "jobs": 1})
            self.assertEqual(send_review_notices(cfg, [], None)["jobs"], 0)
            send.assert_called_once()
            notice = send.call_args.args[0]
            plain = notice.get_body(("plain",)).get_content()
            self.assertIn("Check your transcript against the stated GPA cutoff.", plain)
            self.assertIn(gap, plain)
            self.assertIn("January 2028", plain)
            self.assertIn(f"job-hunt -Prepare {job_id}", plain)
            self.assertEqual(list(notice.iter_attachments()), [])
            with database() as db:
                row = db.execute("SELECT status,mail_id FROM jobs WHERE id=?", (job_id,)).fetchone()
                self.assertEqual(tuple(row), ("hold", None))
                self.assertFalse(is_suppressed(db, job))
                db.execute("UPDATE jobs SET status='ready' WHERE id=?", (job_id,))
            self.assertEqual(send_ready(cfg, [], None), "sent")
            self.assertEqual(len(list(send.call_args.args[0].iter_attachments())), 1)
        with database() as db:
            self.assertEqual([row[0] for row in db.execute("SELECT kind FROM deliveries ORDER BY rowid")], ["review", "match"])

    def test_match_waits_for_required_grade_sheet_then_sends_one_pdf_in_order(self):
        root = self.add_ready_job()
        cv = labeled_pdf("CV page")
        (root / "output/resume.pdf").write_bytes(cv)
        job = dict(self.job, description=self.job["description"] +
                   "\nPlease attach your resume and academic transcript in a single PDF.")
        reviewed = {"job": job, "result": {"score": 70}}
        with database() as db:
            db.execute("UPDATE jobs SET assessment=?, pdf_sha=?", (json_text(reviewed), hashlib.sha256(cv).hexdigest()))
        cfg = {"send_email": True, "max_age_days": 14, "mail_batch_size": 5,
               "mail": {"sender": "sender@example.com", "recipient": "recipient@example.com"}}
        with patch("pipeline.CV_ROOT", root), patch("pipeline.PRIVATE", root), patch("pipeline.STATE", root), \
                patch("pipeline.deliver", return_value="<fixture@job-hunt.local>") as send:
            self.assertEqual(send_ready(cfg, [], None), "no verified new matches")
            send.assert_not_called()
            with database() as db:
                row = db.execute("SELECT status,detail FROM jobs").fetchone()
                self.assertEqual(row["status"], "ready")
                self.assertIn("Grade sheet required", row["detail"])
                db.execute("UPDATE jobs SET retry_after=NULL")
            (root / "grade-sheet.pdf").write_bytes(labeled_pdf("Transcript page 1", "Transcript page 2"))
            self.assertEqual(send_ready(cfg, [], None), "sent")
            send.assert_called_once()
        message = send.call_args.args[0]
        attachment, = message.iter_attachments()
        self.assertIn("with-Grade-Sheet.pdf", attachment.get_filename())
        with fitz.open(stream=attachment.get_payload(decode=True), filetype="pdf") as merged:
            self.assertEqual([page.get_text().strip() for page in merged],
                             ["CV page", "Transcript page 1", "Transcript page 2"])

    def test_separate_grade_sheet_is_attached_unchanged(self):
        cv = labeled_pdf("CV page")
        grade_sheet = labeled_pdf("Transcript page")
        picks = [({"id": 1, "cv_file": "resume.pdf"}, self.job, {"score": 70}, cv)]
        msg = digest(picks, {"sender": "sender@example.com", "recipient": "recipient@example.com"}, "sample",
                     grade_sheets={1: ("separate", grade_sheet)})
        attachments = {part.get_filename(): part.get_payload(decode=True) for part in msg.iter_attachments()}
        self.assertEqual(attachments, {"01-resume.pdf": cv, "Grade-Sheet.pdf": grade_sheet})

    def test_uncertain_review_notice_is_reserved_across_processing_runs(self):
        root = self.add_ready_job()
        reviewed = {"job": self.job, "result": {"score": 45, "why": "Insufficient evidence for the target track"}}
        with database() as db:
            db.execute("UPDATE jobs SET status='hold',assessment=?,score=44", (json_text(reviewed),))
        cfg = {"send_email": True, "send_review_email": True, "minimum_review_fit": 45, "max_age_days": 14, "mail_batch_size": 5,
               "mail": {"sender": "sender@example.com", "recipient": "recipient@example.com"}}
        with patch("pipeline.STATE", root), patch("pipeline.deliver", side_effect=DeliveryUncertain()) as send:
            self.assertEqual(send_review_notices(cfg, [], None)["jobs"], 0)
            send.assert_not_called()
            with database() as db:
                db.execute("UPDATE jobs SET score=45")
            self.assertEqual(send_review_notices(cfg, [], None)["status"], "uncertain")
            self.assertEqual(send_review_notices(cfg, [], None)["jobs"], 0)
            send.assert_called_once()
        with database() as db:
            self.assertEqual(db.execute("SELECT status FROM jobs").fetchone()[0], "hold")
            self.assertFalse(is_suppressed(db, self.job))

    def test_prepare_requests_a_recheck_and_retains_holds_without_overriding_rejections(self):
        self.add_ready_job()
        cfg = {"max_age_days": 14}
        with database() as db:
            job_id = db.execute("SELECT id FROM jobs").fetchone()[0]
            db.execute("UPDATE jobs SET status='hold'")
        with patch("service.settings", return_value=(cfg, [])), patch("service.submit", return_value={"run": 12}) as submit:
            self.assertEqual(prepare(job_id)["status"], "requested")
            submit.assert_called_once_with("process")
        with database() as db:
            row = db.execute("SELECT * FROM jobs").fetchone()
            self.assertEqual((row["status"], row["prepare_requested"]), ("new", 1))
        held = {"decision": "hold", "score": 45, "why": "A condition needs review", "gaps": ["An eligibility gap"]}
        with patch("pipeline.assess", return_value=held):
            evaluate_job(row, self.job, cfg, [], {}, {}, "current")
        with database() as db:
            after = db.execute("SELECT status,assessment FROM jobs").fetchone()
            self.assertEqual(after["status"], "qualified")
            result = json.loads(after["assessment"])["result"]
            self.assertEqual(result["gaps"], ["An eligibility gap"])
            self.assertTrue(result["user_requested"])
        hard = dict(self.job, description=self.job["description"] + "\nAt least 2 years of professional work experience.")
        with database() as db:
            db.execute("UPDATE jobs SET status='hold',payload=?", (json_text(hard),))
        with patch("service.settings", return_value=(cfg, [])), self.assertRaises(HTTPException) as error:
            prepare(job_id)
        self.assertEqual(error.exception.detail, "Requires prior professional experience")


if __name__ == "__main__":
    unittest.main()
