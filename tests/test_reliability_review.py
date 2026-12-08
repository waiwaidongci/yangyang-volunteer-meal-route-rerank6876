"""Reliability ranking and post-backfill handoff review scenarios.

Covers the operational story: a morning handoff for the risky crew (jia) stays
queryable by its original id, a backfilled late record reorders the list with
the reliable crew (yi) first, every recommendation carries its affected flag,
and each affected handoff receives exactly one durable handling result with
idempotent retries.
"""
import json
import subprocess
import sys
import time
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from threading import Thread

from service.application import Application
from service.domain import handoffs
from service.domain.workflow import ACTIONS, REPLAY_ACTIONS, configure
from service.errors import ServiceError
from service.http_api import ApiServer
from tests.test_domain_workflow import Workbench

K = 1796680000          # morning decision instant
START = 1796680600      # service window start
END = 1796682400        # service window end
WINDOW = 14 * 86400

NETWORK = [
    {"from": "depot", "to": "kitchen", "seconds": 30},
    {"from": "kitchen", "to": "hall", "seconds": 40},
    {"from": "hall", "to": "tower", "seconds": 50},
    {"from": "kitchen", "to": "tower", "seconds": 160},
]
PICKUPS = [{"code": "tray-01", "location": "kitchen",
            "start_at": 1796680550, "end_at": 1796681800}]
DELIVERIES = [
    {"code": "hall-3f", "location": "hall", "start_at": 1796680750, "end_at": 1796681100,
     "pickup": "tray-01", "priority": 4, "building": "hall"},
    {"code": "tower-6a", "location": "tower", "start_at": 1796680800, "end_at": 1796681400,
     "pickup": "tray-01", "priority": 5, "building": "tower"},
]
NAMES = {"jia": "甲组", "yi": "乙组"}


def crew_row(identity, name=None):
    row = {"id": identity, "base": "depot", "capacity": 2, "edges": NETWORK,
           "from_at": 1796680500, "until_at": 1796683600}
    if name:
        row["name"] = name
    return row


def route_data(**over):
    data = {"known_at": K, "start_at": START, "end_at": END,
            "pickups": PICKUPS, "deliveries": DELIVERIES,
            "thermal_seconds": 420, "minimum_served": 2}
    data.update(over)
    return data


def late_events_two():
    return [
        {"at": K - 2 * 86400 + 3600, "minutes": 20},
        {"at": K - 8 * 86400 + 1800, "minutes": 45},
    ]


class ReliabilityRankingTests(Workbench):
    def stage_teams(self, ids=("jia", "yi"), feed="team-feed", expected=0):
        rows = [crew_row(cid, NAMES.get(cid)) for cid in ids]
        self.app.dispatch("stage-meal-shifts", {"feed": feed, "rows": rows})
        return self.app.dispatch("publish-meal-route-network",
                                {"feed": feed, "expected_version": expected, "reason": "test"})[0]

    def checkin(self, fact_id, subject, state, at=K - 12, expected=0):
        return self.app.dispatch("record-runner-checkin", {
            "fact_id": fact_id, "subject": subject, "recorded_at": at,
            "effective_at": at, "state": state, "expected_event": expected})[0]

    def rerank(self, plan_id, **over):
        return self.app.dispatch("rerank-meal-routes", {"plan_id": plan_id, **route_data(**over)})[0]

    def open_handoff(self, handoff_id, plan_id="morning-plan", option="jia",
                     actor="op-lin", at=K + 8):
        return self.app.dispatch("open-meal-handoff", {
            "plan_id": plan_id, "option_id": option, "handoff": handoff_id,
            "actor": actor, "at": at})[0]

    def morning_scene(self, with_yi_handoff=True):
        self.stage_teams()
        self.checkin("jia-1", "jia", {"on_duty": True, "capacity": 2})
        morning = self.rerank("morning-plan")
        self.assertEqual([option["id"] for option in morning["options"]], ["jia", "yi"])
        self.app.dispatch("open-meal-handoff", {
            "plan_id": "morning-plan", "option_id": "jia", "handoff": "jia-h",
            "actor": "op-lin", "at": K + 8})
        if with_yi_handoff:
            self.app.dispatch("open-meal-handoff", {
                "plan_id": "morning-plan", "option_id": "yi", "handoff": "yi-h",
                "actor": "op-lin", "at": K + 9})
        self.checkin("late-jia-1", "jia",
                     {"on_duty": True, "capacity": 2, "late_records": late_events_two()},
                     at=K + 120, expected=1)
        return morning

    def review_payload(self, **over):
        data = {"correction_id": "late-jia-1", "review_id": "review-1", "actor": "op-disp",
                "at": K + 130, "known_at": K + 130, "window_seconds": WINDOW,
                "start_at": START, "end_at": END, "pickups": PICKUPS, "deliveries": DELIVERIES,
                "thermal_seconds": 420, "minimum_served": 2}
        data.update(over)
        return data

    def review(self, action="review-late-correction", **over):
        return self.app.dispatch(action, self.review_payload(**over))[0]

    def test_late_records_reorder_equal_quality_crews_and_flag_options(self):
        self.morning_scene(with_yi_handoff=False)
        after = self.rerank("after-plan", known_at=K + 130)
        self.assertEqual([o["id"] for o in after["options"]], ["yi", "jia"])
        yi, jia = after["options"]
        self.assertFalse(yi["affected"])
        self.assertEqual(yi["reliability"]["late_count"], 0)
        self.assertTrue(jia["affected"])
        self.assertEqual(jia["affected_reasons"], ["late_records"])
        self.assertEqual(jia["reliability"]["late_count"], 2)
        self.assertEqual(jia["reliability"]["late_minutes"], 65)
        self.assertEqual([e["minutes"] for e in jia["reliability"]["events"]], [45, 20])
        self.assertEqual(jia["crew_name"], "甲组")
        self.assertEqual(yi["crew_name"], "乙组")
        # The original recommendation is frozen under its original plan id.
        original = self.app.dispatch("inspect-proposal", {"plan_id": "morning-plan"})[0]
        first = original["options"][0]
        self.assertEqual(first["id"], "jia")
        self.assertEqual(first["reliability"]["late_count"], 0)
        self.assertFalse(first["affected"])
        shown = self.app.dispatch("inspect-handoff", {"handoff": "jia-h"})[0]
        self.assertEqual(shown["option"]["id"], "jia")
        self.assertEqual(shown["option"]["facts"], {"jia": 1})

    def test_scalar_late_count_is_a_valid_reliability_signal(self):
        self.stage_teams()
        self.checkin("jia-1", "jia", {"on_duty": True, "capacity": 2})
        self.checkin("late-scalar", "jia",
                     {"on_duty": True, "capacity": 2, "late_count": 2, "late_minutes": 65},
                     at=K + 120, expected=1)
        result = self.rerank("scalar-plan", known_at=K + 130)
        self.assertEqual([o["id"] for o in result["options"]], ["yi", "jia"])
        jia = next(o for o in result["options"] if o["id"] == "jia")
        self.assertEqual(jia["reliability"]["late_count"], 2)
        self.assertTrue(jia["affected"])

    def test_review_withdraws_uncommitted_handoff_and_reassigns_once(self):
        self.morning_scene()
        rev = self.review()
        self.assertEqual(rev["plan_id"].startswith("rel-"), True)
        self.assertEqual(rev["status"], "recommendations")
        self.assertEqual([o["id"] for o in rev["options"]], ["yi", "jia"])
        self.assertEqual(rev["summary"], {
            "affected_handoffs": 1, "withdrawn_and_reassigned": 1, "withdrawn": 0,
            "decision_required": 0, "retained_terminal": 0, "unaffected_handoffs": 1})
        disposition = rev["dispositions"][0]
        self.assertEqual(disposition["handoff"], "jia-h")
        self.assertEqual(disposition["affected"], True)
        self.assertEqual(disposition["phase"], "not_committed")
        self.assertEqual(disposition["state_before"], "review")
        self.assertEqual(disposition["state_after"], "cancelled")
        self.assertEqual(disposition["status"], "resolved")
        self.assertEqual(disposition["decision"], "withdraw_and_reassign")
        self.assertEqual(disposition["reason_code"], "reliability_late_history")
        self.assertEqual(disposition["replacement_option"], "yi")
        self.assertTrue(disposition["replacement_handoff"])
        self.assertIn("迟到2次", disposition["basis"])
        self.assertEqual([item["handoff"] for item in rev["unaffected_handoffs"]], ["yi-h"])
        self.assertEqual(rev["unaffected_handoffs"][0]["state"], "review")

        # Original handoff remains queryable with its full trajectory.
        jia_shown = self.app.dispatch("inspect-handoff", {"handoff": "jia-h"})[0]
        self.assertEqual(jia_shown["state"], "cancelled")
        self.assertEqual([e["action"] for e in jia_shown["history"]], ["open", "cancel"])
        self.assertEqual(jia_shown["option"]["id"], "jia")

        # The replacement is a fresh review handoff for the new top crew.
        replacement_id = disposition["replacement_handoff"]
        replacement = self.app.dispatch("inspect-handoff", {"handoff": replacement_id})[0]
        self.assertEqual(replacement["state"], "review")
        self.assertEqual(replacement["sequence"], 1)
        self.assertEqual(replacement["option"]["id"], "yi")
        self.assertEqual(replacement["plan_id"], rev["plan_id"])

        # Unaffected handoff keeps its original state and sequence.
        yi_shown = self.app.dispatch("inspect-handoff", {"handoff": "yi-h"})[0]
        self.assertEqual(yi_shown["state"], "review")
        self.assertEqual(yi_shown["sequence"], 1)
        self.assertEqual([e["action"] for e in yi_shown["history"]], ["open"])

        # Retrying the same 补录 through the primary action and an alias returns
        # the identical result and creates no extra lists/handoffs/placeholders.
        retry_alias = self.review(action="review-correction-handoffs")
        retry_primary = self.review()
        self.assertEqual(retry_alias, rev)
        self.assertEqual(retry_primary, rev)
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM reliability_reviews").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM handoff_impacts").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM work_handoffs").fetchone()[0], 3)
            self.assertEqual(db.execute(
                "SELECT count(*) FROM work_transitions WHERE handoff='jia-h'").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT count(*) FROM work_claims").fetchone()[0], 0)

    def test_review_retry_with_different_payload_is_conflict(self):
        self.morning_scene(with_yi_handoff=False)
        self.review()
        with self.assertRaises(ServiceError) as failure:
            self.review(review_id="review-different")
        self.assertEqual(failure.exception.code, "correction_review_conflict")
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM reliability_reviews").fetchone()[0], 1)

    def test_unknown_correction_is_404(self):
        with self.assertRaises(ServiceError) as failure:
            self.review(correction_id="missing-backfill", review_id="r-x")
        self.assertEqual(failure.exception.code, "correction_unknown")

    def test_review_can_reuse_the_saved_source_plan_and_backfill_id_alias(self):
        self.morning_scene(with_yi_handoff=False)
        result = self.app.dispatch("review-late-correction", {
            "backfill_id": "late-jia-1", "plan_id": "morning-plan",
            "actor": "op-disp", "at": K + 130})[0]
        self.assertEqual(result["dispositions"][0]["decision"], "withdraw_and_reassign")
        self.assertEqual(result["source_plan_id"], "morning-plan")
        self.assertEqual(self.app.dispatch("inspect-handoff", {"handoff": "jia-h"})[0]["state"],
                         "cancelled")

    def test_approved_handoff_keep_commitment_needs_basis_and_is_unique(self):
        self.stage_teams()
        self.checkin("jia-1", "jia", {"on_duty": True, "capacity": 2})
        self.rerank("morning-plan")
        self.open_handoff("jia-h", "morning-plan", "jia")
        approved = self.app.dispatch("review-meal-handoff", {
            "handoff": "jia-h", "expected_sequence": 1, "action": "approve",
            "actor": "op-mira", "at": K + 20, "note": "复核通过"})[0]
        self.assertEqual(approved["state"], "approved")
        self.checkin("late-jia-1", "jia",
                     {"on_duty": True, "capacity": 2, "late_count": 2, "late_minutes": 65},
                     at=K + 120, expected=1)
        rev = self.review()
        disposition = rev["dispositions"][0]
        self.assertEqual(disposition["status"], "decision_required")
        self.assertEqual(disposition["phase"], "approved_before_window")
        self.assertEqual(disposition["state_before"], "approved")
        self.assertEqual(disposition["choices"], ["keep_commitment", "withdraw"])
        self.assertEqual(disposition["policy_hint"], "withdraw")
        self.assertIsNone(disposition["decision"])
        with self.app.storage.connection() as db:
            self.assertEqual(len(handoffs.occupied(db, START, END)), 1)

        # Business basis (non-empty note) is mandatory.
        with self.assertRaises(ServiceError) as failure:
            self.app.dispatch("resolve-handoff-impact", {
                "handoff": "jia-h", "decision": "keep_commitment", "actor": "op-mira",
                "at": K + 140, "reason_code": "commitment_honored", "note": ""})
        self.assertEqual(failure.exception.status, 422)

        decision = {
            "handoff": "jia-h", "decision": "keep_commitment", "actor": "op-mira",
            "at": K + 140, "reason_code": "commitment_honored",
            "note": "甲组已审批且资源区间已锁定；两次迟到为近两周历史记录，本次窗口路线可完成，保留承诺并现场提醒"}
        kept = self.app.dispatch("resolve-handoff-impact", decision)[0]
        self.assertEqual(kept["decision"], "keep_commitment")
        self.assertEqual(kept["state"], "approved")
        with self.app.storage.connection() as db:
            self.assertEqual(len(handoffs.occupied(db, START, END)), 1)
            row = db.execute("SELECT decision, status, reason_code FROM handoff_impacts").fetchone()
            self.assertEqual(tuple(row), ("keep_commitment", "resolved", "commitment_honored"))
        # Identical retry is idempotent; a different outcome is rejected.
        self.assertEqual(self.app.dispatch("resolve-handoff-impact", decision)[0], kept)
        with self.assertRaises(ServiceError) as failure:
            self.app.dispatch("resolve-handoff-impact", {
                **decision, "decision": "withdraw", "at": K + 150,
                "reason_code": "reliability_risk", "note": "改判撤回"})
        self.assertEqual(failure.exception.code, "impact_resolved")
        # The recorded review sheet keeps its original decision_required snapshot.
        self.assertEqual(self.review(), rev)

    def test_approved_handoff_withdraw_releases_claims_and_reassigns(self):
        self.stage_teams()
        self.checkin("jia-1", "jia", {"on_duty": True, "capacity": 2})
        self.rerank("morning-plan")
        self.open_handoff("jia-h", "morning-plan", "jia")
        self.app.dispatch("review-meal-handoff", {
            "handoff": "jia-h", "expected_sequence": 1, "action": "approve",
            "actor": "op-mira", "at": K + 20, "note": "复核通过"})
        self.checkin("late-jia-1", "jia",
                     {"on_duty": True, "capacity": 2, "late_records": late_events_two()},
                     at=K + 120, expected=1)
        rev = self.review()
        self.assertEqual(rev["dispositions"][0]["status"], "decision_required")
        decision = {
            "handoff": "jia-h", "decision": "withdraw", "actor": "op-mira", "at": K + 140,
            "reason_code": "reliability_late_history",
            "note": "近两周两次迟到且乙组同窗口可接替，撤回甲组承诺、释放占位并改派乙组",
            "reassign": True}
        resolved = self.app.dispatch("decide-handoff-impact", decision)[0]
        self.assertEqual(resolved["decision"], "withdraw")
        self.assertEqual(resolved["state"], "cancelled")
        self.assertTrue(resolved["replacement_handoff"])
        with self.app.storage.connection() as db:
            self.assertEqual(handoffs.occupied(db, START, END), [])
            history = [r["action"] for r in db.execute(
                "SELECT action FROM work_transitions WHERE handoff='jia-h' ORDER BY sequence")]
            self.assertEqual(history, ["open", "approve", "cancel"])
        replacement = self.app.dispatch("inspect-handoff",
                                        {"handoff": resolved["replacement_handoff"]})[0]
        self.assertEqual(replacement["state"], "review")
        self.assertEqual(replacement["option"]["id"], "yi")
        self.assertEqual(replacement["plan_id"], rev["plan_id"])
        # Retrying the decision changes nothing.
        self.assertEqual(self.app.dispatch("resolve-handoff-impact", decision)[0], resolved)
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM work_handoffs").fetchone()[0], 2)
            self.assertEqual(db.execute(
                "SELECT count(*) FROM work_transitions WHERE handoff='jia-h'").fetchone()[0], 3)

    def test_manual_decision_for_uncommitted_review_can_withdraw_and_reassign(self):
        self.morning_scene(with_yi_handoff=False)
        rev = self.review(auto_reassign=False)
        disposition = rev["dispositions"][0]
        self.assertEqual(disposition["status"], "decision_required")
        self.assertEqual(disposition["choices"], ["withdraw_and_reassign", "keep_commitment"])
        self.assertEqual(self.app.dispatch("inspect-handoff", {"handoff": "jia-h"})[0]["state"],
                         "review")
        resolved = self.app.dispatch("resolve-handoff-impact", {
            "handoff": "jia-h", "decision": "withdraw_and_reassign", "actor": "op-mira",
            "at": K + 140, "reason_code": "reliability_late_history",
            "note": "复核确认迟到风险，撤回未出发交接并改派乙组"})[0]
        self.assertEqual(resolved["state"], "cancelled")
        self.assertEqual(resolved["decision"], "withdraw_and_reassign")
        self.assertTrue(resolved["replacement_handoff"])

    def test_inline_decisions_resolve_approved_handoff_in_one_review_call(self):
        self.stage_teams()
        self.checkin("jia-1", "jia", {"on_duty": True, "capacity": 2})
        self.rerank("morning-plan")
        self.open_handoff("jia-h", "morning-plan", "jia")
        self.app.dispatch("review-meal-handoff", {
            "handoff": "jia-h", "expected_sequence": 1, "action": "approve",
            "actor": "op-mira", "at": K + 20, "note": "复核通过"})
        self.checkin("late-jia-1", "jia",
                     {"on_duty": True, "capacity": 2, "late_count": 2}, at=K + 120, expected=1)
        payload = self.review_payload(decisions=[{
            "handoff": "jia-h", "decision": "keep_commitment", "actor": "op-mira",
            "at": K + 140, "reason_code": "commitment_honored",
            "note": "已审批承诺保留，提醒甲组注意后续准点"}])
        rev = self.app.dispatch("review-late-correction", payload)[0]
        disposition = rev["dispositions"][0]
        self.assertEqual(disposition["status"], "resolved")
        self.assertEqual(disposition["decision"], "keep_commitment")
        self.assertEqual(disposition["state_after"], "approved")
        shown = self.app.dispatch("inspect-handoff", {"handoff": "jia-h"})[0]
        self.assertEqual(shown["state"], "approved")
        # Retrying the identical one-call payload returns the final recorded sheet.
        retry = self.app.dispatch("review-late-correction", payload)[0]
        self.assertEqual(retry, rev)
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM handoff_impacts").fetchone()[0], 1)
            self.assertEqual(db.execute(
                "SELECT count(*) FROM work_transitions WHERE handoff='jia-h'").fetchone()[0], 2)

    def test_completed_handoff_is_retained_without_state_change(self):
        self.stage_teams()
        self.checkin("jia-1", "jia", {"on_duty": True, "capacity": 2})
        self.rerank("morning-plan")
        self.open_handoff("jia-h", "morning-plan", "jia")
        self.app.dispatch("review-meal-handoff", {
            "handoff": "jia-h", "expected_sequence": 1, "action": "approve",
            "actor": "op-mira", "at": K + 20, "note": "审批"})
        self.app.dispatch("review-meal-handoff", {
            "handoff": "jia-h", "expected_sequence": 2, "action": "complete",
            "actor": "op-mira", "at": START, "note": "送达完成"})
        self.checkin("late-jia-1", "jia",
                     {"on_duty": True, "capacity": 2, "late_count": 2}, at=K + 120, expected=1)
        rev = self.review()
        disposition = rev["dispositions"][0]
        self.assertEqual(disposition["decision"], "retain_terminal")
        self.assertEqual(disposition["status"], "resolved")
        self.assertIsNone(disposition["replacement_handoff"])
        shown = self.app.dispatch("inspect-handoff", {"handoff": "jia-h"})[0]
        self.assertEqual(shown["state"], "completed")

    def test_standalone_late_record_is_idempotent_and_drives_review(self):
        self.stage_teams()
        first = self.app.dispatch("record-late-record", {
            "record_id": "late-batch-1", "subject": "jia", "recorded_at": K + 120,
            "events": late_events_two()})[0]
        self.assertEqual(first["late_count"], 2)
        retry = self.app.dispatch("record-late", {
            "record_id": "late-batch-1", "subject": "jia", "recorded_at": K + 120,
            "late_records": late_events_two()})[0]
        self.assertEqual(retry, first)
        with self.assertRaises(ServiceError) as failure:
            self.app.dispatch("record-late-record", {
                "record_id": "late-batch-1", "subject": "jia", "recorded_at": K + 120,
                "events": [{"at": K - 100, "minutes": 9}]})
        self.assertEqual(failure.exception.code, "late_record_conflict")
        rev = self.app.dispatch("review-late-correction", self.review_payload(
            correction_id="late-batch-1", review_id="batch-review"))[0]
        self.assertEqual(rev["correction"]["kind"], "late_record")
        self.assertEqual([o["id"] for o in rev["options"]], ["yi", "jia"])

    def test_new_team_published_after_morning_enters_the_candidate_list(self):
        self.stage_teams(ids=("jia", "yi"), feed="morning-feed", expected=0)
        self.checkin("jia-1", "jia", {"on_duty": True, "capacity": 2})
        self.rerank("morning-plan")
        self.open_handoff("jia-h", "morning-plan", "jia")
        # A new source release adds a brand-new crew (zz-group) after the morning plan.
        rows = [crew_row("jia", "甲组"), crew_row("yi", "乙组"), crew_row("zz-group", "新班组")]
        self.app.dispatch("stage-meal-shifts", {"feed": "afternoon-feed", "rows": rows})
        published = self.app.dispatch("publish-meal-route-network", {
            "feed": "afternoon-feed", "expected_version": 1, "reason": "新增班组目录"})[0]
        self.assertEqual(published["version"], 2)
        self.checkin("late-jia-1", "jia",
                     {"on_duty": True, "capacity": 2, "late_count": 2}, at=K + 120, expected=1)
        rev = self.review()
        self.assertEqual(rev["version"], 2)
        ids = [o["id"] for o in rev["options"]]
        self.assertEqual(ids[0], "yi")
        self.assertIn("zz-group", ids)
        self.assertEqual(ids[-1], "jia")

    def test_forty_crews_list_compiles_within_one_second_and_retry_has_no_duplicates(self):
        rows = [crew_row(f"crew-{index:02d}") for index in range(40)]
        self.app.dispatch("stage-meal-shifts", {"feed": "big-feed", "rows": rows})
        self.app.dispatch("publish-meal-route-network",
                          {"feed": "big-feed", "expected_version": 0, "reason": "40 crews"})
        self.app.dispatch("record-late-record", {
            "record_id": "late-big-00", "subject": "crew-00", "recorded_at": K + 200,
            "events": [{"at": K - 3 * 86400, "minutes": 30},
                       {"at": K - 10 * 86400, "minutes": 25}]})
        rerank_data = {"plan_id": "big-rerank", **route_data(known_at=K + 210, limit=100)}
        started = time.perf_counter()
        big_list = self.app.dispatch("rerank-meal-routes", rerank_data)[0]
        rerank_seconds = time.perf_counter() - started
        self.assertLess(rerank_seconds, 1.0, f"rerank took {rerank_seconds:.3f}s")
        self.assertEqual(len(big_list["options"]), 40)
        self.assertEqual(big_list["options"][0]["id"], "crew-01")
        self.assertEqual(big_list["options"][-1]["id"], "crew-00")

        payload = self.review_payload(correction_id="late-big-00", review_id="big-review",
                                     at=K + 211, known_at=K + 211)
        started = time.perf_counter()
        rev = self.app.dispatch("review-late-correction", payload)[0]
        review_seconds = time.perf_counter() - started
        self.assertLess(review_seconds, 1.0, f"review took {review_seconds:.3f}s")
        self.assertEqual(len(rev["options"]), 40)
        self.assertEqual(rev["options"][0]["id"], "crew-01")
        self.assertEqual(rev["options"][-1]["id"], "crew-00")
        risky = next(o for o in rev["options"] if o["id"] == "crew-00")
        self.assertTrue(risky["affected"])

        retry = self.app.dispatch("review-late-correction", payload)[0]
        self.assertEqual(retry, rev)
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM reliability_reviews").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM reliability_late_records").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM business_plans").fetchone()[0], 2)

    def test_cli_exposes_review_actions_and_reads_review_list(self):
        root = Path(__file__).resolve().parents[1]
        completed = subprocess.run(
            [sys.executable, "-m", "service", "--db", str(self.path),
             "list-correction-reviews", "--json", "{}"],
            check=True, capture_output=True, text=True, cwd=root, timeout=15)
        parsed = json.loads(completed.stdout)
        self.assertEqual(parsed["result"]["reviews"], [])
        help_output = subprocess.run(
            [sys.executable, "-m", "service", "--help"],
            check=True, capture_output=True, text=True, cwd=root, timeout=15).stdout
        for name in ("review-late-correction", "resolve-handoff-impact",
                     "record-late-record", "inspect-correction-review"):
            self.assertIn(name, help_output)


class ReliabilityHttpTests(unittest.TestCase):
    def test_new_review_action_is_reachable_over_http(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        app = Application(Path(directory.name) / "http-reliability.sqlite3",
                          configure, ACTIONS, REPLAY_ACTIONS)
        server = ApiServer(("127.0.0.1", 0), app)
        self.addCleanup(server.server_close)
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(server.shutdown)
        conn = HTTPConnection(*server.server_address, timeout=3)
        self.addCleanup(conn.close)
        conn.request("POST", "/v1/actions/list-correction-reviews", b"{}",
                     {"Content-Type": "application/json"})
        response = conn.getresponse()
        self.assertEqual(response.status, 200)
        body = json.loads(response.read())
        self.assertEqual(body["result"]["reviews"], [])
