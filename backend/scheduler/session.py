"""In-memory session state for the local, single-user v1 app (SPEC §11's hosting decision):
one instructor's upload, acknowledgements, requests, working hours and solve job, held in
server memory only -- never persisted to disk, never shared across users, since v1 has exactly
one (the developer, operating the app on the instructor's behalf, §11)."""

from dataclasses import dataclass

from scheduler.models import ParseResult


@dataclass
class Session:
    parsed: ParseResult | None = None

    def reset(self) -> None:
        self.parsed = None


session = Session()
