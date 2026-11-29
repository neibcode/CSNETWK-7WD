"""Timeout-incident bookkeeping (RFC Ã‚Â§Ã‚Â§10-12). Pure state; no sockets or clocks of its own.

One peer's private timeout is only an *observation*. A peer is removed globally only when
every other live peer has independently reported the same `(offender, incident_id)`.
"""

from __future__ import annotations

INCIDENT_TTL = 30.0  # seconds a report stays usable (provisional)


class IncidentTracker:
    def __init__(self, ttl: float = INCIDENT_TTL):
        self.ttl = ttl
        self._reports: dict[tuple[int, str], dict] = {}
        self._expired: set[tuple[int, str]] = set()

    def add(self, offender: int, incident_id: str, reporter: int, now: float) -> bool:
        """Record one independent reporter; return False for self-reports and stale incidents."""
        key = (offender, incident_id)
        if reporter == offender or key in self._expired:
            return False
        entry = self._reports.setdefault(key, {"first_seen": now, "reporters": set()})
        if now - entry["first_seen"] >= self.ttl:
            self._expire(key)
            return False
        entry["reporters"].add(reporter)
        return True

    def reporters(self, offender: int, incident_id: str) -> frozenset:
        entry = self._reports.get((offender, incident_id))
        return frozenset(entry["reporters"]) if entry else frozenset()

    def confirmed(self, offender: int, incident_id: str, live) -> bool:
        """True only if every live peer other than the offender reported this exact incident."""
        required = set(live) - {offender}
        return bool(required) and required <= self.reporters(offender, incident_id)

    def prune(self, now: float) -> list[tuple[int, str]]:
        """Retire incidents older than the TTL; late reports for them are ignored."""
        stale = [key for key, e in self._reports.items() if now - e["first_seen"] >= self.ttl]
        for key in stale:
            self._expire(key)
        return stale

    def forget(self, offender: int) -> None:
        """Drop everything about a peer that has been removed."""
        for key in [k for k in self._reports if k[0] == offender]:
            self._expire(key)

    def _expire(self, key) -> None:
        self._reports.pop(key, None)
        self._expired.add(key)