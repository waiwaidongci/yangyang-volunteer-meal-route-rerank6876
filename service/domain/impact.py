"""Compatibility module for the post-backfill handoff review.

The implementation lives in :mod:`service.domain.corrections`; this module keeps
the ``impact`` naming available to callers and tests.
"""
from .corrections import (  # noqa: F401
    DECISIONS,
    configure,
    inspect_review,
    list_reviews,
    replacement_handoff_id,
    resolve_impact,
    review_correction,
)
