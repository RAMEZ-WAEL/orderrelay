import logging
import random
import time
from datetime import timedelta

from odoo import api, fields, models
from odoo.tools import SQL

from ..services.transactions import in_new_transaction
from ..services.woo_client import StoreError

_logger = logging.getLogger(__name__)

LEASE = timedelta(seconds=120)
MAX_BACKOFF_SECONDS = 900
RUN_BUDGET_SECONDS = 45


class WorkerLost(Exception):
    """Every allowed attempt was started, and none came back to report its result."""


class RelayJobMixin(models.AbstractModel):
    """Durable background work: the table row *is* the queue entry.

    A worker first commits a claim (one more attempt, plus a lease), then does the work in a second
    transaction. If the process dies, PostgreSQL discards the unfinished work and the row becomes due
    again when its lease ends. The attempt was already counted, so a job that kills its worker cannot
    loop forever.
    """

    _name = "relay.job.mixin"
    _description = "Durable background job"

    state = fields.Selection(
        [("pending", "Queued"), ("done", "Done"), ("failed", "Needs attention")],
        default="pending", required=True, readonly=True)
    attempts = fields.Integer(default=0, required=True, readonly=True)  # SQL increments it, so never NULL
    next_attempt_at = fields.Datetime(default=fields.Datetime.now, required=True, readonly=True)
    last_error = fields.Char(readonly=True)

    # -- To implement ---------------------------------------------------------------------------
    _job_group_by = ("id",)  # rows equal on these columns are claimed and finished together
    _job_cron = None  # XML ID of the scheduled action that drains the queue

    def _perform(self, attempt):
        """Do the work and set the final state. Runs as the store's integration user."""
        raise NotImplementedError

    def _exhausted(self, message, unexpected):
        """Called when the last allowed attempt failed; must leave something a person can act on."""
        raise NotImplementedError

    # -- Worker ---------------------------------------------------------------------------------
    @api.model
    def _drain(self):
        """Scheduled entry point: process due jobs until none is left or the time budget is used."""
        deadline = time.monotonic() + RUN_BUDGET_SECONDS
        in_cron = bool(self.env.context.get("ir_cron_progress_id"))
        while claim := in_new_transaction(self.env, lambda env, _: env[self._name]._claim()):
            self._run(*claim)
            if in_cron:
                self.env["ir.cron"]._commit_progress(1, remaining=0)
            if time.monotonic() > deadline:
                self._wake()
                break

    @api.model
    def _claim(self):
        """Take the oldest due job and its group: (store id, job ids), or None when idle.

        SKIP LOCKED lets several workers cooperate without waiting for each other.
        """
        self.flush_model()
        now = fields.Datetime.now()
        group = SQL(", ").join(SQL.identifier(name) for name in self._job_group_by)
        table = SQL.identifier(self._table)
        self.env.cr.execute(SQL(
            """
            WITH head AS (
                SELECT %(group)s FROM %(table)s
                 WHERE state = 'pending' AND next_attempt_at <= %(now)s
                 ORDER BY next_attempt_at, id LIMIT 1 FOR UPDATE SKIP LOCKED
            ), due AS (
                SELECT id FROM %(table)s
                 WHERE state = 'pending' AND next_attempt_at <= %(now)s
                   AND (%(group)s) IN (SELECT %(group)s FROM head)
                   FOR UPDATE SKIP LOCKED
            )
            UPDATE %(table)s SET attempts = attempts + 1, next_attempt_at = %(lease)s
             WHERE id IN (SELECT id FROM due) RETURNING id, store_id
            """,
            group=group, table=table, now=now, lease=now + LEASE,
        ))
        rows = self.env.cr.fetchall()
        self.invalidate_model(["attempts", "next_attempt_at"])
        return (rows[0][1], sorted(row[0] for row in rows)) if rows else None

    @api.model
    def _run(self, store_id, job_ids):
        # The jobs themselves may be newer than this cursor's snapshot; only the store is read here.
        engine = self.env["relay.store"].browse(store_id)._as_engine()
        started, result = time.monotonic(), "ok"

        def perform(env, attempt):
            jobs = env[self._name].browse(job_ids)
            if max(jobs.mapped("attempts")) > jobs.store_id.max_attempts:
                raise WorkerLost
            jobs._perform(attempt)

        try:
            in_new_transaction(engine.env, perform)
        except WorkerLost:
            result = "The worker was stopped during every attempt; see the server log"
            self._fail(engine, job_ids, result, unexpected=True)
        except StoreError as error:
            result = str(error)  # contains no URL query, body or credential
            self._fail(engine, job_ids, str(error), unexpected=False)
        except Exception as error:
            result = "unexpected error"
            _logger.exception("OrderRelay: unexpected error in %s%s", self._name, tuple(job_ids))
            self._fail(engine, job_ids, f"Unexpected {type(error).__name__}; see the server log", unexpected=True)
        _logger.info(
            "OrderRelay: job=%s ids=%s store=%s ms=%.0f result=%s", self._name, ",".join(map(str, job_ids)), store_id,
            (time.monotonic() - started) * 1000, result)

    @api.model
    def _fail(self, engine, job_ids, message, unexpected):
        def record(env, _attempt):
            jobs = env[self._name].browse(job_ids)
            store = jobs[0].store_id
            attempts = max(jobs.mapped("attempts"))
            if attempts >= store.max_attempts:
                jobs.write({"state": "failed", "last_error": message})
                jobs._exhausted(message, unexpected)
                return
            delay = min(store.retry_base_seconds * 2 ** (attempts - 1), MAX_BACKOFF_SECONDS)
            due = fields.Datetime.now() + timedelta(seconds=delay * random.uniform(1, 1.25))  # noqa: S311 - jitter
            jobs.write({"next_attempt_at": due, "last_error": message})
            jobs._wake(at=due)

        in_new_transaction(engine.env, record)

    @api.model
    def _wake(self, at=None):
        """Ask the scheduler to run after this transaction commits.

        Elevated on purpose: the integration user cannot read or edit scheduled actions, and this only
        ever triggers the one action named by the class.
        """
        self.env.ref(self._job_cron).sudo()._trigger(at)
