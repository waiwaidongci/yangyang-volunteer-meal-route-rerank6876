"""Bind the online feed, facts, planning and review operations."""
from . import corrections, feeds, handoffs, operations, planning, reliability
from . import meal_routes as rules


def configure(db):
    feeds.configure(db)
    operations.configure(db)
    planning.configure(db)
    handoffs.configure(db)
    corrections.configure(db)


def stage(db, data):
    return feeds.stage(db, data, rules.normalize)


def submit(db, data):
    return operations.submit(db, data, rules.fact)


def recommend(db, data):
    return planning.make(db, data, rules, handoffs.occupied)


def recheck(db, data):
    return planning.compare(db, data, rules, handoffs.occupied)


def transition(db, data):
    return handoffs.transition(db, data, rules)


def review_correction(db, data):
    return corrections.review_correction(db, data, rules)


def resolve_impact(db, data):
    return corrections.resolve_impact(db, data, rules)


ACTIONS = {
    "stage-meal-shifts": stage,
    "publish-meal-route-network": feeds.publish,
    "record-runner-checkin": submit,
    "rerank-meal-routes": recommend,
    "open-meal-handoff": handoffs.open_review,
    "review-meal-handoff": transition,
    "inspect-proposal": planning.inspect,
    "recheck-proposal": recheck,
    "list-proposals": planning.review_queue,
    "inspect-handoff": handoffs.detail,
    "list-pending-handoffs": handoffs.inbox,
    "inspect-claimed-slots": handoffs.conflicts,
    "feed-publications": feeds.history,
    "fact-history": operations.timeline,
    "facts-at": operations.by_subject,
    "feed-fact-changes": operations.changes,
    "compare-live-facts": operations.reconcile,
    # Reliability signals and post-backfill handoff review.
    "record-late-record": reliability.record_late,
    "record-late": reliability.record_late,
    "submit-late-record": reliability.record_late,
    "record-late-correction": reliability.record_late,
    "record-lateness": reliability.record_late,
    "review-late-correction": review_correction,
    "review-correction-handoffs": review_correction,
    "review-correction": review_correction,
    "review-backfill": review_correction,
    "review-backfill-handoffs": review_correction,
    "review-after-backfill": review_correction,
    "review-handoffs-after-correction": review_correction,
    "review-reliability-correction": review_correction,
    "review-late-records": review_correction,
    "reliability-review": review_correction,
    "reliability-rerank": recommend,
    "resolve-handoff-impact": resolve_impact,
    "decide-handoff-impact": resolve_impact,
    "resolve-correction-handoff": resolve_impact,
    "record-handoff-resolution": resolve_impact,
    "inspect-correction-review": corrections.inspect_review,
    "inspect-handoff-impact": corrections.inspect_review,
    "correction-review": corrections.inspect_review,
    "list-correction-reviews": corrections.list_reviews,
    "list-handoff-impacts": corrections.list_reviews,
    **rules.ACTIONS,
}

REPLAY_ACTIONS = set()
