from fastapi import FastAPI, UploadFile

from scheduler.models import Issue, ParseResult
from scheduler.parser import parse_workbook
from scheduler.session import session

app = FastAPI(title="Driving Lesson Scheduler")


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


def _issue_dict(issue: Issue) -> dict:
    return {
        "severity": issue.severity.value,
        "code": issue.code,
        "row": issue.row,
        "column": issue.column,
        "student_id": issue.student_id,
        "detail": issue.detail,
        "dropped": issue.dropped,
    }


def _validation_summary(parsed: ParseResult) -> dict:
    """SPEC §2 step 2's validation screen content: counts and every issue, never the parsed
    students' own data (names, addresses, ...) -- those stay server-side until a later screen
    needs them, and are never logged (CLAUDE.md)."""
    return {
        "student_count": len(parsed.students),
        "window_count": parsed.window_count,
        "option_count": parsed.option_count,
        "issues": [_issue_dict(i) for i in parsed.issues],
        "acknowledged": session.validation_acknowledged,
    }


@app.post("/api/upload")
async def upload(file: UploadFile) -> dict:
    """Parses the uploaded export in memory (SPEC §11: never stored by default) and replaces
    any previous session -- there is one upload in flight at a time (§11's v1 hosting decision:
    one user, one machine)."""
    content = await file.read()
    session.reset()
    session.parsed = parse_workbook(content)
    return _validation_summary(session.parsed)


@app.get("/api/validation")
def validation() -> dict:
    """Re-reads the current session's validation summary (e.g. after a page refresh), without
    requiring a fresh upload."""
    if session.parsed is None:
        return {"error": "NO_UPLOAD"}
    return _validation_summary(session.parsed)


@app.post("/api/validation/acknowledge")
def acknowledge_validation() -> dict:
    """SPEC §2 step 2: "Solve stays blocked until he acknowledges that list." A fresh upload
    clears this (Session.reset), so acknowledging one week's issues never silently carries over
    to the next week's upload."""
    if session.parsed is None:
        return {"error": "NO_UPLOAD"}
    session.validation_acknowledged = True
    return _validation_summary(session.parsed)
