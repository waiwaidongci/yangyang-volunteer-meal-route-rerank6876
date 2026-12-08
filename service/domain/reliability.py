"""Reliability ranking evidence: backfilled late records and per-crew views.

Late evidence reaches the ranking through two durable channels:

* timestamped runner facts (`record-runner-checkin`) whose ``state`` may carry
  structured ``late_records`` events or a window-scoped scalar ``late_count``;
* dedicated backfill batches (`record-late-record`) stored under a stable
  ``record_id`` so a retried 补录 never writes the events twice.

The ranking uses the view as a tie-breaker *after* the route-quality objectives
(priority coverage, served stops, buildings, completion time), so a crew with
late history never outranks an otherwise equal reliable crew.
"""
import json

from ..codec import payload_hash
from ..errors import ServiceError
from . import feeds

DEFAULT_WINDOW_SECONDS = 14 * 24 * 3600  # 近两周
MIN_WINDOW_SECONDS = 3600
MAX_WINDOW_SECONDS = 90 * 24 * 3600
MAX_LATE_EVENTS = 20
# Two late arrivals inside the look-back window is the operational risk line
# called out by the morning backfill ("近两周迟到两次").
RISK_LATE_COUNT = 2

LATE_EVENT_FIELDS = ("at", "minutes")
FACT_LATE_FIELDS = ("late_records", "late_events", "lates",
                    "late_count", "recent_late_count",
                    "late_minutes", "late_total_minutes")


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS reliability_late_records (
            record_id TEXT PRIMARY KEY,
            subject TEXT NOT NULL,
            recorded_at INTEGER NOT NULL,
            effective_at INTEGER NOT NULL,
            events TEXT NOT NULL,
            note TEXT NOT NULL DEFAULT '',
            digest TEXT NOT NULL
        )
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS reliability_late_subject
        ON reliability_late_records(subject)
    """)


def validate_events(value):
    """Validate and normalize a list of late arrival events."""
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_LATE_EVENTS:
        raise ValueError(f"late events need 1–{MAX_LATE_EVENTS} records")
    events = []
    for item in value:
        if not isinstance(item, dict):
            raise ValueError("each late event needs at and minutes")
        feeds.fields(item, LATE_EVENT_FIELDS)
        at = feeds.timestamp(item["at"], "late.at")
        minutes = feeds.number(item["minutes"], "late.minutes", 1, 600)
        events.append({"at": at, "minutes": minutes})
    events.sort(key=lambda event: (event["at"], event["minutes"]))
    return events


def _event_pairs(raw):
    pairs = []
    if not isinstance(raw, list):
        return pairs
    for item in raw:
        if isinstance(item, dict) and type(item.get("at")) is int and type(item.get("minutes")) is int:
            pairs.append((item["at"], item["minutes"]))
    return pairs


def events_from_state(state):
    """Extract late event pairs from any supported fact-state spelling."""
    if not isinstance(state, dict):
        return []
    for key in ("late_records", "late_events", "lates"):
        pairs = _event_pairs(state.get(key))
        if pairs:
            return pairs
    return []


def scalar_summary(state):
    """Read a window-scoped scalar late summary (the 补录 statement shorthand)."""
    if not isinstance(state, dict):
        return None
    count = state.get("late_count", state.get("recent_late_count"))
    if count is None or type(count) is not int or not 0 <= count <= 100:
        return None
    minutes = state.get("late_minutes", state.get("late_total_minutes", 0))
    if type(minutes) is not int or not 0 <= minutes <= 10000:
        minutes = 0
    return {"late_count": count, "late_minutes": minutes}


def zero_view(window):
    return {"window_seconds": window, "late_count": 0, "late_minutes": 0, "events": []}


def build_view(events, state, known_at, window):
    """Build the reliability view for one crew at the decision instant."""
    if events:
        recent = [{"at": at, "minutes": minutes} for at, minutes in events
                  if known_at - window <= at <= known_at]
        recent.sort(key=lambda event: (event["at"], event["minutes"]))
        return {"window_seconds": window, "late_count": len(recent),
                "late_minutes": sum(event["minutes"] for event in recent), "events": recent}
    scalar = scalar_summary(state)
    if scalar is not None:
        # A scalar backfill statement is already scoped to the configured window.
        return {"window_seconds": window, "late_count": scalar["late_count"],
                "late_minutes": scalar["late_minutes"], "events": []}
    return zero_view(window)


def index(db, states, known_at, window):
    """Map every crew visible to the fact snapshot plus standalone 补录 batches."""
    extra = {}
    for row in db.execute("SELECT subject, events FROM reliability_late_records"):
        for event in json.loads(row["events"]):
            extra.setdefault(row["subject"], []).append((event["at"], event["minutes"]))
    result = {}
    for subject, fact in states.items():
        events = events_from_state(fact.state) + extra.get(subject, [])
        result[subject] = build_view(events, fact.state, known_at, window)
    for subject, events in extra.items():
        result.setdefault(subject, build_view(events, {}, known_at, window))
    return result


def correction_public(correction):
    return {key: correction[key] for key in (
        "kind", "id", "subject", "event", "recorded_at", "effective_at",
        "late_count", "late_minutes", "events")}


def resolve_correction(db, correction_id):
    """Resolve a 补录 identifier (runner fact id or late-record id) to its evidence."""
    row = db.execute("SELECT * FROM operation_facts WHERE fact_id=?", (correction_id,)).fetchone()
    if row:
        from . import operations  # local import: operations only depends on feeds
        fact = operations.Fact.from_row(row)
        events = events_from_state(fact.state)
        view = build_view(events, fact.state, fact.recorded_at, DEFAULT_WINDOW_SECONDS)
        return {"kind": "runner_fact", "id": correction_id, "subject": fact.subject,
                "event": fact.number, "recorded_at": fact.recorded_at,
                "effective_at": fact.effective_at, "state": fact.state,
                "late_count": view["late_count"], "late_minutes": view["late_minutes"],
                "events": view["events"]}
    row = db.execute("SELECT * FROM reliability_late_records WHERE record_id=?",
                     (correction_id,)).fetchone()
    if row:
        events = json.loads(row["events"])
        return {"kind": "late_record", "id": correction_id, "subject": row["subject"],
                "event": None, "recorded_at": row["recorded_at"],
                "effective_at": row["effective_at"],
                "state": {"late_records": events},
                "late_count": len(events),
                "late_minutes": sum(event["minutes"] for event in events),
                "events": events}
    raise ServiceError(404, "correction_unknown",
                       "No backfilled late record uses this identifier")


def record_late(db, data):
    """Record a standalone backfill batch of late arrivals, idempotent by record_id."""
    feeds.fields(data, ("record_id", "subject", "recorded_at"),
                 ("events", "late_records", "late_events", "effective_at", "note"))
    record_id = feeds.token(data["record_id"], "record_id")
    subject = feeds.token(data["subject"], "subject")
    recorded_at = feeds.timestamp(data["recorded_at"], "recorded_at")
    raw_events = data.get("events", data.get("late_records", data.get("late_events")))
    events = validate_events(raw_events)
    effective_at = (feeds.timestamp(data["effective_at"], "effective_at")
                    if "effective_at" in data else recorded_at)
    note = feeds.text(data["note"], "note", 200) if data.get("note") else ""
    digest = payload_hash({"subject": subject, "recorded_at": recorded_at,
                           "effective_at": effective_at, "events": events, "note": note})
    old = db.execute("SELECT * FROM reliability_late_records WHERE record_id=?",
                     (record_id,)).fetchone()
    if old:
        if old["digest"] != digest:
            raise ServiceError(409, "late_record_conflict",
                               "Record identifier already names different late events")
        return present_record(old)
    db.execute(
        "INSERT INTO reliability_late_records(record_id, subject, recorded_at, effective_at, events, note, digest)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (record_id, subject, recorded_at, effective_at,
         json.dumps(events, ensure_ascii=False, sort_keys=True, separators=(",", ":")), note, digest))
    return {"record_id": record_id, "subject": subject, "recorded_at": recorded_at,
            "effective_at": effective_at, "events": events, "late_count": len(events), "note": note}


def present_record(row):
    events = json.loads(row["events"])
    return {"record_id": row["record_id"], "subject": row["subject"],
            "recorded_at": row["recorded_at"], "effective_at": row["effective_at"],
            "events": events, "late_count": len(events), "note": row["note"]}
