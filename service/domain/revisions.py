"""Compatibility alias for :mod:`service.domain.route_revisions`.

The incremental route-revision capability lives in ``route_revisions`` alongside
``meal_routes``; this module re-exports its public surface for callers that use the
shorter ``revisions`` name.
"""
from .route_revisions import (  # noqa: F401
    ACTOR,
    KINDS,
    RECORD_ID,
    REROUTE,
    STATE_ROUTE,
    STATE_WITHDRAWN,
    WITHDRAW,
    active_release,
    configure,
    crew_history,
    current_network,
    effective_catalog,
    history,
    inspect,
    pointer_version,
    publication,
    publish,
    submit,
)
