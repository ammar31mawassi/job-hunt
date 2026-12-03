"""Read posting requests and assemble application PDFs from local files."""

import re

import fitz


TRANSCRIPT = re.compile(r"\b(?:transcripts?|grade[ -]?(?:sheets?|reports?)|marks?[ -]?sheets?|(?:record|statement) of grades)\b|"
                        r"ג[י]?ליון ציונים|תדפיס ציונים|דו[\"״]?ח ציונים", re.I)
CV = re.compile(r"\b(?:cvs?|r[eé]sum[eé]s?|curriculum vitae)\b|קורות חיים|קו[\"״]?ח", re.I)
REQUEST = re.compile(r"\b(?:attach|upload|submit|enclose|include|send|provide|append|combine|merge)\b|"
                     r"\b(?:must|should) be (?:attached|uploaded|submitted|included|sent|provided|combined|merged)\b|"
                     r"לצרף|להעלות|לשלוח|להגיש|מצורף|יש לצרף|חובה לצרף", re.I)
DOCUMENTS = re.compile(r"\b(?:required (?:application )?documents|application materials|attachments required)\b|"
                       r"מסמכים נדרשים|מסמכים להגשה", re.I)
REQUIRED = re.compile(r"\b(?:are required|is required|must accompany|mandatory)\b|חובה", re.I)
SKIP = re.compile(r"\b(?:do not|don't|need not)\s+(?:attach|upload|submit|include|send|provide)\b|"
                  r"\b(?:optional|not (?:needed|required|necessary)|(?:may|might) be (?:required|requested)|"
                  r"may (?:attach|upload|submit|include|send|provide)|upon request|if selected|later in the process|"
                  r"(?:at|in|during) (?:a |the )?later stage)\b|"
                  r"אין לצרף|אין צורך|לא נדרש|בשלב מאוחר", re.I)
SINGLE = re.compile(r"\b(?:single|one|same|1|combined)\s+(?:combined\s+)?(?:pdf|file|document|attachment)\b|"
                    r"(?:קובץ|מסמך)\s+(?:אחד|יחיד|משותף)|(?:באותו|באותה)\s+(?:קובץ|מסמך)", re.I)
COMBINE = re.compile(r"\b(?:combined?|merged?)\b|לאחד|למזג", re.I)
PAIR = re.compile(r"\b(?:both|them|those|the two)\b|שניהם|שני המסמכים|את שניהם", re.I)
SEPARATE = re.compile(r"\bseparat(?:e|ely)\b|בנפרד|קובץ נפרד", re.I)
MAX_GRADE_SHEET_BYTES = 8_000_000


class GradeSheetError(ValueError):
    pass


def transcript_details(description):
    parts = [part.strip() for part in re.split(r"\n+|(?<=[!?;])\s+|(?<=\.)\s+(?=[A-Zא-ת])", description)
             if part.strip()]
    separate = None
    for index, text in enumerate(parts):
        if not TRANSCRIPT.search(text) or SKIP.search(text):
            continue
        brief = len(text.split()) <= 8
        preceding = " ".join(parts[max(0, index - 2):index]) if brief else ""
        context = text if REQUEST.search(text) or DOCUMENTS.search(text) else f"{preceding} {text}".strip()
        if SKIP.search(context):
            continue
        if not (REQUEST.search(context) or DOCUMENTS.search(context) or (CV.search(context) and REQUIRED.search(context))):
            continue
        following = parts[index + 1] if index + 1 < len(parts) else ""
        if not SEPARATE.search(context) and CV.search(context):
            if SINGLE.search(context) or COMBINE.search(context):
                return "combined", context
            if PAIR.search(following) and not SEPARATE.search(following) and (SINGLE.search(following) or COMBINE.search(following)):
                return "combined", context + " " + following
        separate = "separate", context
    return separate


def transcript_request(description):
    details = transcript_details(description)
    return details[0] if details else None


def grade_sheet_attachment(cv, path, mode):
    try:
        with path.open("rb") as handle:
            grade_sheet = handle.read(MAX_GRADE_SHEET_BYTES + 1)
    except OSError as exc:
        raise GradeSheetError("Grade sheet required. Add private/grade-sheet.pdf to continue.") from exc
    if not grade_sheet.startswith(b"%PDF-") or len(grade_sheet) > MAX_GRADE_SHEET_BYTES:
        raise GradeSheetError("Grade sheet requires a readable PDF of at most 8 MB.")
    try:
        with fitz.open(stream=grade_sheet, filetype="pdf") as transcript:
            if not transcript.page_count or transcript.needs_pass:
                raise GradeSheetError("Grade sheet requires a readable PDF without a password.")
            if mode == "separate":
                return grade_sheet
            if transcript.get_sigflags() > 0:
                raise GradeSheetError("A digitally signed grade sheet needs manual preparation for a single-PDF application.")
            with fitz.open(stream=cv, filetype="pdf") as resume, fitz.open() as merged:
                merged.insert_pdf(resume)
                merged.insert_pdf(transcript)
                result = merged.tobytes(garbage=3, deflate=True)
                with fitz.open(stream=result, filetype="pdf") as checked:
                    if checked.page_count != resume.page_count + transcript.page_count:
                        raise GradeSheetError("Could not preserve every CV and grade-sheet page.")
                return result
    except (RuntimeError, fitz.FileDataError) as exc:
        raise GradeSheetError("Could not read the PDF pages for the grade-sheet attachment.") from exc
