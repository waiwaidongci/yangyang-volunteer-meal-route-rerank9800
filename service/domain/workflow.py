"""Bind the online feed, facts, planning and review operations."""
from . import feeds, handoffs, operations, planning, route_revisions
from . import meal_routes as rules


def configure(db):
    feeds.configure(db)
    operations.configure(db)
    planning.configure(db)
    handoffs.configure(db)
    route_revisions.configure(db)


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
    "submit-route-revision": route_revisions.submit,
    "submit-route-revisions": route_revisions.submit,
    "stage-route-revision": route_revisions.submit,
    "stage-route-revisions": route_revisions.submit,
    "submit-route-changes": route_revisions.submit,
    "record-route-revision": route_revisions.submit,
    "publish-route-revision": route_revisions.publish,
    "publish-route-revisions": route_revisions.publish,
    "activate-route-revision": route_revisions.publish,
    "publish-route-changes": route_revisions.publish,
    "route-revision-history": route_revisions.history,
    "route-revisions": route_revisions.history,
    "list-route-revisions": route_revisions.history,
    "inspect-route-revision": route_revisions.inspect,
    "route-revision-detail": route_revisions.inspect,
    "route-revision": route_revisions.inspect,
    "current-route-network": route_revisions.current_network,
    "current-route-networks": route_revisions.current_network,
    "active-route-network": route_revisions.current_network,
    "route-network": route_revisions.current_network,
    "route-release-state": route_revisions.current_network,
    "crew-route-records": route_revisions.crew_history,
    "crew-route-history": route_revisions.crew_history,
    "route-revision-records": route_revisions.crew_history,
    "route-record-history": route_revisions.crew_history,
    **rules.ACTIONS,
}

REPLAY_ACTIONS = set()
