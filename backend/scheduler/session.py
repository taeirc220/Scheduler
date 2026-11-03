"""In-memory session state for the local, single-user v1 app (SPEC §11's hosting decision):
one instructor's upload, acknowledgements, requests, working hours and solve job, held in
server memory only -- never persisted to disk, never shared across users, since v1 has exactly
one (the developer, operating the app on the instructor's behalf, §11)."""

import threading
from dataclasses import dataclass, field

from scheduler.models import LessonType, ParseResult, SolveResult, WorkingRange
from scheduler.places import PlaceEntry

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
    # Places list (SPEC §5.2): survives a fresh upload too, like working_hours -- it's the
    # instructor's own remembered places, not this week's roster. Empty until the alias-list
    # management step; every school resolves as SCHOOL_UNRESOLVED until then.
    places: dict[str, PlaceEntry] = field(default_factory=dict)
    # Solve job (SPEC §12 M4 scope note, layer 3): runs in-process (§11's v1 hosting decision).
    solve_status: str = "idle"  # idle | running | done | error
    solve_result: SolveResult | None = None
    solve_error: str | None = None
    solve_started_at: float | None = None
    solve_thread: threading.Thread | None = None

    def reset(self) -> None:
        self.parsed = None
        self.validation_acknowledged = False
        self.requests = {}
        self.disabled_windows = set()
        self.working_hours_confirmed = False
        self.solve_status = "idle"
        self.solve_result = None
        self.solve_error = None
        self.solve_started_at = None
        self.solve_thread = None


session = Session()
