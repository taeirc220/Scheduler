from typing import Annotated

from fastapi import FastAPI, HTTPException, UploadFile
from pydantic import BaseModel, Field, model_validator

from scheduler.models import DAY_HEADERS, Issue, LessonType, ParseResult, WorkingRange
from scheduler.parser import parse_workbook
from scheduler.session import DEFAULT_REQUEST, session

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


def _find_student(student_id: str):
    student = next(
        (s for s in session.parsed.students if s.id == student_id), None,
    ) if session.parsed else None
    if student is None:
        raise HTTPException(status_code=404, detail="STUDENT_NOT_FOUND")
    return student


def _student_requests_dict(student) -> dict:
    lesson_types = session.requests.get(student.id, DEFAULT_REQUEST)
    return {
        "id": student.id,
        "name": student.name,
        "special_requests": student.special_requests,
        "lesson_types": [t.value for t in lesson_types],
        "windows": [
            {
                "index": index, "day": w.day, "start": w.start, "end": w.end,
                "places": [p.value for p in w.places],
                "enabled": (student.id, index) not in session.disabled_windows,
            }
            for index, w in enumerate(student.windows)
        ],
    }


@app.get("/api/requests")
def get_requests() -> dict:
    """SPEC §2 step 3: per-student lesson count/type, special-requests text, and each raw
    window's on/off state -- in upload order (parse row order), not alphabetised, so it matches
    what the instructor sees in the export."""
    if session.parsed is None:
        return {"error": "NO_UPLOAD"}
    return {"students": [_student_requests_dict(s) for s in session.parsed.students]}


class SetRequests(BaseModel):
    lesson_types: Annotated[list[LessonType], Field(min_length=0, max_length=3)]


@app.post("/api/requests/{student_id}")
def set_requests(student_id: str, body: SetRequests) -> dict:
    """How many lessons (0-3) and of what type for this student this week (SPEC §6.3)."""
    student = _find_student(student_id)
    session.requests[student_id] = tuple(body.lesson_types)
    return _student_requests_dict(student)


class SetWindowEnabled(BaseModel):
    enabled: bool


@app.post("/api/requests/{student_id}/windows/{index}/toggle")
def toggle_window(student_id: str, index: int, body: SetWindowEnabled) -> dict:
    """Turns one raw window on or off (SPEC §2): a disabled window produces no candidates, same
    as if the student had never offered it. Soft preferences are a future upgrade (SPEC §12
    "Later (not v1)") -- this is a hard on/off only."""
    student = _find_student(student_id)
    if not 0 <= index < len(student.windows):
        raise HTTPException(status_code=404, detail="WINDOW_NOT_FOUND")
    key = (student_id, index)
    if body.enabled:
        session.disabled_windows.discard(key)
    else:
        session.disabled_windows.add(key)
    return _student_requests_dict(student)


def _working_hours_summary() -> dict:
    return {
        "working_hours": {
            str(day): [{"start": r.start, "end": r.end} for r in ranges]
            for day, ranges in session.working_hours.items()
        },
        "confirmed": session.working_hours_confirmed,
    }


@app.get("/api/working-hours")
def get_working_hours() -> dict:
    """SPEC §2 step 4 / §5.1: the instructor's own weekly ranges, independent of any upload."""
    return _working_hours_summary()


class Range(BaseModel):
    start: int = Field(ge=0, le=24 * 60)
    end: int = Field(ge=0, le=24 * 60)

    @model_validator(mode="after")
    def _end_after_start(self) -> "Range":
        if self.end <= self.start:
            raise ValueError("end must be after start")
        return self


class SetWorkingHours(BaseModel):
    working_hours: dict[int, list[Range]]

    @model_validator(mode="after")
    def _known_days(self) -> "SetWorkingHours":
        if any(not 0 <= day < len(DAY_HEADERS) for day in self.working_hours):
            raise ValueError(f"day must be 0-{len(DAY_HEADERS) - 1}")
        return self


@app.post("/api/working-hours")
def set_working_hours(body: SetWorkingHours) -> dict:
    """Setting the hours requires reconfirming them before Solve (SPEC §2) -- a day missing
    from the body, or mapped to an empty list, is a day off (SPEC §5.1)."""
    session.working_hours = {
        day: tuple(WorkingRange(r.start, r.end) for r in ranges)
        for day, ranges in body.working_hours.items()
    }
    session.working_hours_confirmed = False
    return _working_hours_summary()


@app.post("/api/working-hours/confirm")
def confirm_working_hours() -> dict:
    """SPEC §2 step 4: "Solve stays blocked until he confirms them.\""""
    session.working_hours_confirmed = True
    return _working_hours_summary()
