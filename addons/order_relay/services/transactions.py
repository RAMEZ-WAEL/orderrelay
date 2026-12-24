"""Run one unit of background work in its own database transaction, retrying lost races."""
import logging
import random
import time

from odoo import api
from odoo.service.model import PG_CONCURRENCY_EXCEPTIONS_TO_RETRY

_logger = logging.getLogger(__name__)
MAX_TRIES = 6


def in_new_transaction(env, work, tries=MAX_TRIES):
    """Call ``work(env, attempt)`` with a fresh cursor; commit on success, roll back on any error.

    Odoo cursors use REPEATABLE READ. When two workers want the same order, PostgreSQL lets one commit
    and aborts the other with a serialization failure. That is the expected outcome of the race, not a
    fault: the loser starts again with a new snapshot, in which the winner's result is visible.
    """
    for attempt in range(1, tries + 1):
        try:
            with env.registry.cursor() as cr:
                return work(api.Environment(cr, env.uid, dict(env.context)), attempt)
        except PG_CONCURRENCY_EXCEPTIONS_TO_RETRY as error:
            if attempt == tries:
                raise
            _logger.info("OrderRelay: %s on attempt %s, retrying", type(error).__name__, attempt)
            time.sleep(random.uniform(0.02, 0.05 * 2 ** attempt))  # noqa: S311 - jitter
    raise AssertionError("unreachable")
