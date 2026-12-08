"""Post-backfill handoff review with one durable result per affected handoff.

A backfilled late record is the business key of a review batch. The batch:

1. compiles a new immutable reliability-ranked list (a normal saved plan, so
   the new list and every original recommendation stay reachable by id);
2. marks every recommendation with whether the correction changes its crew's
   reliability evidence;
3. assesses every in-window handoff for the corrected crew and records exactly
   one disposition per handoff:
   - ``review`` (not yet approved / not departed): atomically cancel the review
     handoff and open a deterministic replacement handoff for the new top
     alternative (撤回改派);
   - ``approved`` (commitment booked, before/after the window start): the
     reviewer records ``keep_commitment`` or ``withdraw`` with a business basis
     via :func:`resolve_impact`;
   - terminal handoffs are recorded as retained history and never touched;
4. retries with the same correction identifier return the stored result and do
   not regenerate lists, handoffs or claims.

Unaffected handoffs are only read and keep their state.
"""
import hashlib
import json

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import feeds, handoffs, planning, reliability

BATCH_MAY = (
    "correction_id", "backfill_id", "review_id", "plan_id", "source_plan_id", "base_plan_id",
    "ranking_plan_id", "list_plan_id",
    "actor", "at", "known_at", "start_at", "end_at",
    "pickups", "deliveries", "thermal_seconds", "minimum_served",
    "reliability_window_seconds", "window_seconds", "limit",
    "auto_reassign", "reassign", "handoffs", "handoff", "note", "decisions",
)

DECISIONS = ("keep_commitment", "withdraw", "withdraw_and_reassign")
RESOLUTION_DECISIONS = ("keep_commitment", "withdraw")


def configure(db):
    reliability.configure(db)
    db.execute("""
        CREATE TABLE IF NOT EXISTS reliability_reviews (
            correction_id TEXT PRIMARY KEY,
            review_id TEXT NOT NULL UNIQUE,
            digest TEXT NOT NULL,
            plan_id TEXT NOT NULL,
            actor TEXT NOT NULL,
            at INTEGER NOT NULL,
            known_at INTEGER NOT NULL,
            window_seconds INTEGER NOT NULL,
            response TEXT NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS handoff_impacts (
            handoff TEXT PRIMARY KEY REFERENCES work_handoffs(id),
            correction_id TEXT NOT NULL REFERENCES reliability_reviews(correction_id),
            review_id TEXT NOT NULL,
            crew TEXT NOT NULL,
            plan_id TEXT NOT NULL,
            option_id TEXT,
            phase TEXT NOT NULL,
            state_before TEXT NOT NULL,
            status TEXT NOT NULL,
            decision TEXT,
            reason_code TEXT,
            basis TEXT NOT NULL,
            candidate_option TEXT,
            replacement_handoff TEXT,
            decided_by TEXT,
            decided_at INTEGER,
            note TEXT
        )
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS handoff_impacts_correction
        ON handoff_impacts(correction_id)
    """)


def replacement_handoff_id(handoff_id):
    """Stable, token-safe replacement id derived from the original handoff."""
    return "reassign-" + hashlib.sha256(handoff_id.encode("utf-8")).hexdigest()[:20]


def _correction_id(data):
    cid = data.get("correction_id") or data.get("backfill_id")
    if cid is None:
        raise ValueError("correction_id is required")
    return feeds.token(cid, "correction_id")


def _window(data):
    raw = data.get("reliability_window_seconds", data.get("window_seconds",
                                                          reliability.DEFAULT_WINDOW_SECONDS))
    return feeds.number(raw, "reliability_window_seconds",
                        reliability.MIN_WINDOW_SECONDS, reliability.MAX_WINDOW_SECONDS)


def _stops_to_input(stops, extra_fields):
    """Rebuild list-shaped stop input from the parsed maps stored in a plan request."""
    rebuilt = []
    for stop in stops.values():
        item = {"code": stop["code"], "location": stop["location"],
                "start_at": stop["first"], "end_at": stop["last"]}
        for key in extra_fields:
            if key in stop:
                item[key] = stop[key]
        rebuilt.append(item)
    return rebuilt


def _load_request(db, data):
    """Return (known_at, start, end, route_fields, source_plan_id).

    The request is taken from inline rerank fields or from an explicitly named
    saved source plan (`source_plan_id` / `base_plan_id`).
    """
    source_id = data.get("source_plan_id") or data.get("base_plan_id")
    if source_id is not None:
        source = planning.get(db, feeds.token(source_id, "source_plan_id"))
        request = json.loads(source["request"])
        known = feeds.timestamp(data.get("known_at", source["known_at"]), "known_at")
        start = feeds.timestamp(data.get("start_at", source["start_at"]), "start_at")
        end = feeds.timestamp(data.get("end_at", source["end_at"]), "end_at")
        fields = {
            "pickups": _stops_to_input(request["pickups"], ()),
            "deliveries": _stops_to_input(request["deliveries"],
                                          ("pickup", "priority", "building")),
            "thermal_seconds": request["thermal_seconds"],
            "minimum_served": request["minimum_served"]}
        return known, start, end, fields, source["plan_id"]
    missing = [key for key in ("known_at", "start_at", "end_at", "pickups", "deliveries",
                               "thermal_seconds", "minimum_served") if key not in data]
    if missing:
        raise ValueError(f"Review needs the rerank request or a source_plan_id; missing {sorted(missing)}")
    known = feeds.timestamp(data["known_at"], "known_at")
    start, end = feeds.interval(data)
    fields = {key: data[key] for key in ("pickups", "deliveries",
                                         "thermal_seconds", "minimum_served")}
    return known, start, end, fields, None


def _phase(handoff, at):
    state = handoff["state"]
    if state == "review":
        return "not_committed"
    if state == "approved":
        if at < handoff["p_start"]:
            return "approved_before_window"
        if at < handoff["p_end"]:
            return "in_service"
        return "window_closed"
    return f"terminal_{state}"


def _basis(correction, window, old_rank, new_rank, replacement, phase):
    days = window // 86400
    parts = [f"补录 {correction['id']} 指向班组 {correction['subject']}"]
    if correction["late_count"]:
        sentence = f"近{days}天迟到{correction['late_count']}次"
        if correction["late_minutes"]:
            sentence += f"、累计{correction['late_minutes']}分钟"
        parts.append(sentence)
    else:
        parts.append("补录未携带迟到次数")
    if old_rank:
        parts.append(f"原推荐列第{old_rank}位")
    if new_rank:
        parts.append(f"可靠性重排列第{new_rank}位")
    if replacement is not None:
        parts.append(f"同窗口合格接替班组 {replacement['id']}（新名单首位非风险班组）")
    parts.append(f"交接阶段 {phase}")
    return "；".join(parts)


def _short_note(basis):
    note = basis if len(basis) <= 190 else basis[:189] + "…"
    return note


def _policy_hint(phase, correction, replacement):
    risky = correction["late_count"] >= reliability.RISK_LATE_COUNT
    if phase == "not_committed":
        return "withdraw_and_reassign"
    if phase == "approved_before_window" and risky and replacement is not None:
        return "withdraw"
    if phase == "in_service" or phase == "window_closed":
        return "keep_commitment"
    return "withdraw" if risky and replacement is not None else "keep_commitment"


def _impact_dict(row):
    return {key: row[key] for key in row.keys()}


def _disposition(h, *, phase, state_before, state_after, status, decision, reason_code, basis,
                 candidate_option, replacement_handoff, replacement_option, actor, at,
                 decided_by=None, decided_at=None, note=None, choices=None, policy_hint=None):
    disposition = {
        "handoff": h["id"], "plan_id": h["plan_id"], "option_id": h["option_id"],
        "crew": h["option_id"], "affected": True, "phase": phase,
        "state_before": state_before, "state_after": state_after,
        "status": status, "decision": decision, "resolution": decision,
        "choices": choices, "policy_hint": policy_hint,
        "reason_code": reason_code, "basis": basis,
        "candidate_option": candidate_option,
        "replacement_handoff": replacement_handoff,
        "replacement_option": replacement_option,
        "actor": actor, "at": at,
        "decided_by": decided_by, "decided_at": decided_at, "note": note,
    }
    return disposition


def review_correction(db, data, rules):
    feeds.fields(data, (), BATCH_MAY)
    cid = _correction_id(data)
    digest = payload_hash(data)
    prior = db.execute("SELECT digest, response FROM reliability_reviews WHERE correction_id=?",
                       (cid,)).fetchone()
    if prior:
        if prior["digest"] != digest:
            raise ServiceError(409, "correction_review_conflict",
                               "This backfill already produced a review with different input")
        return json.loads(prior["response"])

    correction = reliability.resolve_correction(db, cid)
    actor = feeds.token(data.get("actor", "op-review"), "actor")
    window = _window(data)
    auto_reassign = (feeds.boolean(data["auto_reassign"], "auto_reassign")
                     if "auto_reassign" in data else True)

    scope = data.get("handoffs", data.get("handoff"))
    scope_ids = None
    if scope is not None:
        raw_scope = scope if isinstance(scope, list) else [scope]
        if not isinstance(raw_scope, list) or not 1 <= len(raw_scope) <= 100:
            raise ValueError("handoffs must name 1–100 identifiers")
        scope_ids = [feeds.token(item, "handoffs") for item in raw_scope]
        if len(set(scope_ids)) != len(scope_ids):
            raise ValueError("handoffs must name distinct identifiers")

    review_id = feeds.token(data.get("review_id", "cr-" + hashlib.sha256(cid.encode()).hexdigest()[:16]),
                            "review_id")
    ranking_id = data.get("ranking_plan_id") or data.get("list_plan_id")
    source_plan_id = None
    if ranking_id is not None:
        # Reuse a reliability list already compiled via rerank-meal-routes.
        ranking_row = planning.get(db, feeds.token(ranking_id, "ranking_plan_id"))
        plan = planning.present(ranking_row)
        plan_id = ranking_row["plan_id"]
        known = feeds.timestamp(data.get("known_at", ranking_row["known_at"]), "known_at")
        start, end = ranking_row["start_at"], ranking_row["end_at"]
    else:
        inline_request = "pickups" in data or "deliveries" in data
        source_ref = data.get("source_plan_id") or data.get("base_plan_id")
        if source_ref is None and not inline_request and data.get("plan_id"):
            # A bare plan_id naming a saved plan means "reuse that plan's request".
            candidate = feeds.token(data["plan_id"], "plan_id")
            if db.execute("SELECT 1 FROM business_plans WHERE plan_id=?", (candidate,)).fetchone():
                source_ref = candidate
        derived_id = "rel-" + hashlib.sha256(cid.encode()).hexdigest()[:16]
        if source_ref is not None:
            known, start, end, fields, source_plan_id = _load_request(
                db, {**data, "source_plan_id": source_ref})
            plan_id = derived_id
        else:
            known, start, end, fields, source_plan_id = _load_request(db, data)
            plan_id = feeds.token(data.get("plan_id", derived_id), "plan_id")
        if known > start:
            raise ValueError("Review timestamp cannot follow the start of the service window")
        # The review list is a complete capability + reliability ranking for impact
        # assessment, not a new booking: existing commitments (including the very
        # handoff under review) must not hide the corrected crew from the list.
        # Real resource conflicts are still enforced when a replacement is approved.
        plan_data = {"plan_id": plan_id, "known_at": known, "start_at": start, "end_at": end,
                     "limit": 100, "reliability_window_seconds": window, "correction_id": cid,
                     **fields}
        plan = planning.make(db, plan_data, rules, lambda _db, _start, _end: [])

    at = feeds.timestamp(data["at"], "at") if "at" in data else known
    if at < known:
        raise ValueError("Review action time cannot predate the review known_at")

    crew = correction["subject"]
    new_options = plan["options"]
    new_rank = {option["id"]: index + 1 for index, option in enumerate(new_options)}
    replacement_option = next((option for option in new_options if option["id"] != crew), None)

    # Snapshot active handoffs in the service window before this review mutates
    # anything, so freshly opened replacements are not reported as unaffected.
    window_active = db.execute(
        """SELECT h.id, h.state, h.option_id, h.plan_id
           FROM work_handoffs h JOIN business_plans p ON h.plan_id=p.plan_id
           WHERE p.start_at=? AND p.end_at=? AND h.state IN ('review','approved')
           ORDER BY h.touched_at, h.id""", (start, end)).fetchall()

    if scope_ids is not None:
        marks = ",".join("?" for _ in scope_ids)
        rows = db.execute(
            f"""SELECT h.*, p.start_at AS p_start, p.end_at AS p_end, p.plan_id AS p_plan
                FROM work_handoffs h JOIN business_plans p ON h.plan_id=p.plan_id
                WHERE h.id IN ({marks}) ORDER BY h.touched_at, h.id""", scope_ids).fetchall()
        found_ids = {row["id"] for row in rows}
        missing = [hid for hid in scope_ids if hid not in found_ids]
        if missing:
            raise ServiceError(404, "handoff_unknown",
                               f"No handoff with identifier {missing[0]}")
    else:
        rows = db.execute(
            """SELECT h.*, p.start_at AS p_start, p.end_at AS p_end, p.plan_id AS p_plan
               FROM work_handoffs h JOIN business_plans p ON h.plan_id=p.plan_id
               WHERE h.option_id=? AND p.start_at=? AND p.end_at=?
               ORDER BY h.touched_at, h.id""", (crew, start, end)).fetchall()

    dispositions = []
    impact_rows = []
    for h in rows:
        if h["option_id"] != crew:
            # Explicitly scoped handoff belonging to another crew: never touched.
            continue
        existing_impact = db.execute("SELECT * FROM handoff_impacts WHERE handoff=?",
                                     (h["id"],)).fetchone()
        original_plan = planning.get(db, h["plan_id"])
        original_options = json.loads(original_plan["options"])
        old_rank = next((index + 1 for index, option in enumerate(original_options)
                         if option["id"] == h["option_id"]), None)
        phase = _phase(h, at)
        basis = _basis(correction, window, old_rank, new_rank.get(crew),
                       replacement_option, phase)

        if existing_impact is not None:
            dispositions.append(_disposition(
                h, phase=existing_impact["phase"], state_before=existing_impact["state_before"],
                state_after=h["state"], status=existing_impact["status"],
                decision=existing_impact["decision"], reason_code=existing_impact["reason_code"],
                basis=existing_impact["basis"], candidate_option=existing_impact["candidate_option"],
                replacement_handoff=existing_impact["replacement_handoff"],
                replacement_option=next((o["id"] for o in new_options
                                         if o["id"] == existing_impact["candidate_option"]), None),
                actor=existing_impact["decided_by"] or actor, at=existing_impact["decided_at"] or at,
                decided_by=existing_impact["decided_by"], decided_at=existing_impact["decided_at"],
                note=existing_impact["note"],
                choices=DECISIONS if existing_impact["status"] == "decision_required" else None,
                policy_hint=_policy_hint(phase, correction, replacement_option)))
            continue

        if h["state"] == "review" and auto_reassign:
            note = _short_note(basis)
            handoffs.transition(db, {
                "handoff": h["id"], "expected_sequence": h["sequence"], "action": "cancel",
                "actor": actor, "at": at, "note": note}, rules)
            current = handoffs.get(db, h["id"])
            rep_id = None
            rep_option_id = None
            if replacement_option is not None:
                rep_id = replacement_handoff_id(h["id"])
                rep_option_id = replacement_option["id"]
                open_at = at if known <= at <= start else (known if at < known else start)
                handoffs.open_review(db, {
                    "plan_id": plan_id, "option_id": rep_option_id, "handoff": rep_id,
                    "actor": actor, "at": open_at})
            decision = "withdraw_and_reassign" if rep_id else "withdrawn"
            impact_rows.append((h["id"], cid, review_id, crew, plan_id, h["option_id"], phase,
                                h["state"], "resolved", decision, "reliability_late_history",
                                basis, rep_option_id, rep_id, actor, at, note))
            dispositions.append(_disposition(
                h, phase=phase, state_before=h["state"], state_after=current["state"],
                status="resolved", decision=decision, reason_code="reliability_late_history",
                basis=basis, candidate_option=rep_option_id, replacement_handoff=rep_id,
                replacement_option=rep_option_id, actor=actor, at=at, note=note,
                policy_hint=decision))
        elif h["state"] == "review":
            # Explicit confirmation path for an uncommitted review handoff.
            cand = replacement_option["id"] if replacement_option else None
            hint = _policy_hint(phase, correction, replacement_option)
            impact_rows.append((h["id"], cid, review_id, crew, plan_id, h["option_id"], phase,
                                h["state"], "decision_required", None, None, basis, cand,
                                None, None, None, None))
            dispositions.append(_disposition(
                h, phase=phase, state_before=h["state"], state_after=h["state"],
                status="decision_required", decision=None, reason_code=None, basis=basis,
                candidate_option=cand, replacement_handoff=None, replacement_option=cand,
                actor=actor, at=at, choices=["withdraw_and_reassign", "keep_commitment"],
                policy_hint=hint))
        elif h["state"] == "approved":
            hint = _policy_hint(phase, correction, replacement_option)
            impact_rows.append((h["id"], cid, review_id, crew, plan_id, h["option_id"], phase,
                                h["state"], "decision_required", None, None, basis,
                                replacement_option["id"] if replacement_option else None,
                                None, None, None, None))
            dispositions.append(_disposition(
                h, phase=phase, state_before=h["state"], state_after=h["state"],
                status="decision_required", decision=None, reason_code=None, basis=basis,
                candidate_option=replacement_option["id"] if replacement_option else None,
                replacement_handoff=None,
                replacement_option=replacement_option["id"] if replacement_option else None,
                actor=actor, at=at, choices=list(RESOLUTION_DECISIONS), policy_hint=hint))
        else:
            decision = "retain_terminal"
            impact_rows.append((h["id"], cid, review_id, crew, plan_id, h["option_id"], phase,
                                h["state"], "resolved", decision, "terminal_state_preserved",
                                basis, None, None, actor, at,
                                f"交接已处于 {h['state']}，保留原轨迹与记录"))
            dispositions.append(_disposition(
                h, phase=phase, state_before=h["state"], state_after=h["state"],
                status="resolved", decision=decision, reason_code="terminal_state_preserved",
                basis=basis, candidate_option=None, replacement_handoff=None,
                replacement_option=None, actor=actor, at=at,
                note=f"交接已处于 {h['state']}，保留原轨迹与记录"))

    resolved_handoffs = {item["handoff"] for item in dispositions}
    unaffected = [{"handoff": row["id"], "state": row["state"], "option_id": row["option_id"],
                   "plan_id": row["plan_id"], "affected": False}
                  for row in window_active if row["id"] not in resolved_handoffs]

    result = dict(plan)
    result.update({
        "review_id": review_id, "correction_id": cid,
        "correction": reliability.correction_public(correction),
        "source_plan_id": source_plan_id, "window_seconds": window,
        "actor": actor, "at": at, "known_at": known, "generated": True,
        "dispositions": dispositions, "resolutions": dispositions,
        "handoffs": dispositions, "handoff_reviews": dispositions, "impact_reviews": dispositions,
        "unaffected_handoffs": unaffected,
        "summary": {
            "affected_handoffs": len(dispositions),
            "withdrawn_and_reassigned": sum(d["decision"] == "withdraw_and_reassign"
                                            for d in dispositions),
            "withdrawn": sum(d["decision"] == "withdrawn" for d in dispositions),
            "decision_required": sum(d["status"] == "decision_required" for d in dispositions),
            "retained_terminal": sum(d["decision"] == "retain_terminal" for d in dispositions),
            "unaffected_handoffs": len(unaffected),
        },
    })

    db.execute(
        "INSERT INTO reliability_reviews(correction_id, review_id, digest, plan_id, actor, at,"
        " known_at, window_seconds, response) VALUES (?,?,?,?,?,?,?,?,?)",
        (cid, review_id, digest, plan_id, actor, at, known, window, encode(result)))
    db.executemany(
        """INSERT INTO handoff_impacts(handoff, correction_id, review_id, crew, plan_id, option_id,
           phase, state_before, status, decision, reason_code, basis, candidate_option,
           replacement_handoff, decided_by, decided_at, note)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", impact_rows)

    # Optional one-call reviewer decisions for the decision_required impacts.
    inline = data.get("decisions")
    if inline is not None:
        if not isinstance(inline, list) or not 1 <= len(inline) <= 100:
            raise ValueError("decisions must be a list of 1–100 resolution objects")
        by_handoff = {item["handoff"]: item for item in dispositions}
        for entry in inline:
            if not isinstance(entry, dict):
                raise ValueError("each decision needs handoff/decision/actor/at/note")
            decision_data = dict(entry)
            decision_data.setdefault("actor", actor)
            decision_data.setdefault("at", at)
            applied = resolve_impact(db, decision_data, rules)
            target = by_handoff.get(applied["handoff"])
            if target is not None:
                target.update({
                    "status": "resolved", "decision": applied["decision"],
                    "resolution": applied["decision"], "reason_code": applied["reason_code"],
                    "note": applied["note"], "decided_by": applied["actor"],
                    "decided_at": applied["at"], "state_after": applied["state"],
                    "replacement_handoff": applied["replacement_handoff"],
                })
        result["summary"] = {
            "affected_handoffs": len(dispositions),
            "withdrawn_and_reassigned": sum(d["decision"] == "withdraw_and_reassign"
                                            for d in dispositions),
            "withdrawn": sum(d["decision"] == "withdrawn" for d in dispositions),
            "decision_required": sum(d["status"] == "decision_required" for d in dispositions),
            "retained_terminal": sum(d["decision"] == "retain_terminal" for d in dispositions),
            "unaffected_handoffs": len(unaffected),
        }
        db.execute("UPDATE reliability_reviews SET response=? WHERE correction_id=?",
                   (encode(result), cid))
    return result


def _impact_response(db, row, decision, actor, at, reason_code, note, replacement_handoff):
    current = handoffs.get(db, row["handoff"])
    return {
        "handoff": row["handoff"], "correction_id": row["correction_id"],
        "review_id": row["review_id"], "crew": row["crew"],
        "decision": decision, "resolution": decision,
        "reason_code": reason_code, "note": note, "actor": actor, "at": at,
        "state": current["state"], "sequence": current["sequence"],
        "replacement_handoff": replacement_handoff,
        "impact": _impact_dict(db.execute("SELECT * FROM handoff_impacts WHERE handoff=?",
                                          (row["handoff"],)).fetchone()),
        "handoff_detail": handoffs.present(db, current),
    }


def resolve_impact(db, data, rules):
    feeds.fields(data, ("handoff", "actor", "at", "note"),
                 ("decision", "action", "reassign", "reason_code", "reason", "expected_sequence"))
    hid = feeds.token(data["handoff"], "handoff")
    decision = data.get("decision", data.get("action"))
    if decision is None:
        raise ValueError("decision is required: keep_commitment, withdraw or withdraw_and_reassign")
    decision = feeds.token(decision, "decision")
    if decision not in DECISIONS:
        raise ValueError("decision must be keep_commitment, withdraw or withdraw_and_reassign")
    actor = feeds.token(data["actor"], "actor")
    at = feeds.timestamp(data["at"], "at")
    reason_raw = data.get("reason_code", data.get("reason", "manual_review"))
    reason_code = feeds.token(reason_raw, "reason_code")
    note = feeds.text(data["note"], "note", 200)
    reassign = feeds.boolean(data["reassign"], "reassign") if "reassign" in data else False

    row = db.execute("SELECT * FROM handoff_impacts WHERE handoff=?", (hid,)).fetchone()
    if row is None:
        raise ServiceError(404, "impact_unknown",
                            "This handoff is not covered by a correction review")
    if row["decision"] is not None:
        same = (row["decision"] == decision and row["reason_code"] == reason_code
                and row["note"] == note and row["decided_by"] == actor and row["decided_at"] == at)
        if same:
            return _impact_response(db, row, row["decision"], row["decided_by"],
                                    row["decided_at"], row["reason_code"], row["note"],
                                    row["replacement_handoff"])
        raise ServiceError(409, "impact_resolved",
                           "The affected handoff already has its unique handling result")
    if row["status"] != "decision_required":
        raise ServiceError(409, "impact_not_open",
                           "This impact already reached its handling result")
    current = handoffs.get(db, hid)
    if at < current["touched_at"]:
        raise ServiceError(409, "clock_conflict",
                           "Decision action predates the current handoff state")

    replacement_hid = row["replacement_handoff"]
    recorded_decision = decision
    if decision in ("withdraw", "withdraw_and_reassign"):
        handoffs.transition(db, {
            "handoff": hid, "expected_sequence": current["sequence"], "action": "cancel",
            "actor": actor, "at": at, "note": note}, rules)
        current = handoffs.get(db, hid)
        do_reassign = reassign or decision == "withdraw_and_reassign"
        if do_reassign and row["candidate_option"]:
            replacement_hid = replacement_handoff_id(hid)
            plan_row = planning.get(db, row["plan_id"])
            open_at = at if plan_row["known_at"] <= at <= plan_row["start_at"] else (
                plan_row["start_at"] if at > plan_row["start_at"] else plan_row["known_at"])
            handoffs.open_review(db, {
                "plan_id": row["plan_id"], "option_id": row["candidate_option"],
                "handoff": replacement_hid, "actor": actor, "at": open_at})
        if decision == "withdraw_and_reassign" and not replacement_hid:
            recorded_decision = "withdrawn"

    db.execute(
        """UPDATE handoff_impacts SET status='resolved', decision=?, reason_code=?, note=?,
           decided_by=?, decided_at=?, replacement_handoff=COALESCE(?, replacement_handoff)
           WHERE handoff=?""",
        (recorded_decision, reason_code, note, actor, at, replacement_hid, hid))
    updated = db.execute("SELECT * FROM handoff_impacts WHERE handoff=?", (hid,)).fetchone()
    return _impact_response(db, updated, recorded_decision, actor, at, reason_code, note,
                            replacement_hid)


def inspect_review(db, data):
    feeds.fields(data, (), ("correction_id", "backfill_id", "review_id"))
    cid = data.get("correction_id") or data.get("backfill_id")
    if cid is not None:
        row = db.execute("SELECT * FROM reliability_reviews WHERE correction_id=?",
                         (feeds.token(cid, "correction_id"),)).fetchone()
    else:
        rid = data.get("review_id")
        if rid is None:
            raise ValueError("correction_id or review_id is required")
        row = db.execute("SELECT * FROM reliability_reviews WHERE review_id=?",
                         (feeds.token(rid, "review_id"),)).fetchone()
    if row is None:
        raise ServiceError(404, "correction_review_unknown", "No correction review with this identifier")
    impacts = [dict(item) for item in db.execute(
        "SELECT * FROM handoff_impacts WHERE correction_id=? ORDER BY handoff",
        (row["correction_id"],))]
    return {"review_id": row["review_id"], "correction_id": row["correction_id"],
            "plan_id": row["plan_id"], "actor": row["actor"], "at": row["at"],
            "known_at": row["known_at"], "window_seconds": row["window_seconds"],
            "review": json.loads(row["response"]), "impacts": impacts}


def list_reviews(db, data):
    feeds.fields(data, (), ("limit",))
    limit = feeds.number(data.get("limit", 25), "limit", 1, 100)
    rows = db.execute("""
        SELECT correction_id, review_id, plan_id, actor, at, known_at, window_seconds
        FROM reliability_reviews ORDER BY rowid DESC LIMIT ?
    """, (limit,)).fetchall()
    return {"reviews": [dict(row) for row in rows]}
