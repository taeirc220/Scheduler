"""In-memory session state for the local, single-user v1 app (SPEC §11's hosting decision):
one instructor's upload, acknowledgements, requests, working hours and solve job, held in
server memory only -- never persisted to disk, never shared across users, since v1 has exactly
one (the developer, operating the app on the instructor's behalf, §11)."""

from dataclasses import dataclass, field

from scheduler.models import LessonType, ParseResult, WorkingRange

DEFAULT_REQUEST = (LessonType.STANDARD,)  # SPEC §2/§6.3: one STANDARD request per student


@dataclass
class Session:
    parsed: ParseResult | None = None
    validation_acknowledged: bool = False
    # Per-student request counts/types (SPEC §6.3) and per-window on/off toggles (SPEC §2) --
    # both keyed by student_id; a student with no entry here gets DEFAULT_REQUEST and every
    # window enabled, so these dicts only need to hold what's been *changed* from the default.
    requests: dict[str, tuple[LessonType, ...]] = field(default_factory=dict)
    disabled_windows: set[tuple[str, int]] = field(default_factory=set)  # (student_id, index)
    # Working hours (SPEC §5.1) are the instructor's own, not the upload's -- they survive a
    # fresh upload ("pre-filled from last week's run"); only the confirmation needs repeating
    # each week (SPEC §2: "Solve stays blocked until he confirms them").
    working_hours: dict[int, tuple[WorkingRange, ...]] = field(default_factory=dict)
    working_hours_confirmed: bool = False

    def reset(self) -> None:
        self.parsed = None
        self.validation_acknowledged = False
        self.requests = {}
        self.disabled_windows = set()
        self.working_hours_confirmed = False


session = Session()
