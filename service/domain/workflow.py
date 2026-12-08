"""Bind the online feed, facts, planning and review operations."""
from . import feeds, handoffs, operations, planning
from . import meal_routes as rules


def configure(db):
    feeds.configure(db)
    operations.configure(db)
    planning.configure(db)
    handoffs.configure(db)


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
    **rules.ACTIONS,
}

REPLAY_ACTIONS = set()
