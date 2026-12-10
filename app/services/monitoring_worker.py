"""Durable monitoring worker.

All job state lives in the database: a worker restart (or a second worker process) recovers
pending jobs and reclaims running jobs whose lease expired. Claims are atomic conditional
updates, so a job is processed by one worker at a time and one monitor never has two
concurrent evaluations.
"""

import asyncio
import logging
from datetime import timedelta
from uuid import uuid4

from sqlalchemy import and_, exists, or_, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import aliased

from app.core.logging import new_request_id, request_id_var
from app.models import MonitoredRecommendation, MonitoringJob, ProduceBatch
from app.models.monitoring import LIVE_STATUSES
from app.services.monitoring import (
    Evaluator,
    add_event,
    enqueue_job,
    enqueue_price_changes,
    finalize,
    now_utc,
    terminal_status,
)
from app.services.notification import notify_deadlines

logger = logging.getLogger(__name__)


class MonitoringWorker:
    def __init__(self, application, batch_limit=25):
        self.app = application
        self.factory = application.state.session_factory
        self.settings = application.state.settings
        self.batch_limit = batch_limit

    # ------------------------------------------------------------------ housekeeping

    def expire_due(self, session, now) -> int:
        count = 0
        for monitor in session.scalars(
            select(MonitoredRecommendation).where(MonitoredRecommendation.status.in_(LIVE_STATUSES))
        ).all():
            terminal = terminal_status(
                monitor, session.get(ProduceBatch, monitor.produce_batch_id), now
            )
            if terminal:
                finalize(session, monitor, *terminal, now, settings=self.settings)
                count += 1
        session.commit()
        return count

    def schedule_periodic(self, session, now) -> int:
        count = 0
        for monitor in session.scalars(
            select(MonitoredRecommendation).where(
                MonitoredRecommendation.status == "active",
                MonitoredRecommendation.next_check_at <= now,
            )
        ).all():
            slot = monitor.next_check_at.replace(tzinfo=None).isoformat(timespec="seconds")
            if enqueue_job(
                session,
                monitor,
                "periodic",
                f"periodic:{monitor.id}:{slot}",
                {"slot": slot},
                self.settings.monitoring_max_attempts,
                now,
            ):
                count += 1
        session.commit()
        return count

    # ------------------------------------------------------------------ claiming

    def claim(self, now):
        token = uuid4()
        other = aliased(MonitoringJob)
        claimable = or_(
            and_(MonitoringJob.status == "pending", MonitoringJob.available_at <= now),
            and_(MonitoringJob.status == "running", MonitoringJob.lease_until < now),
        )
        busy = exists().where(
            other.monitor_id == MonitoringJob.monitor_id,
            other.id != MonitoringJob.id,
            other.status == "running",
            other.lease_until >= now,
        )
        with self.factory() as session:
            candidates = session.scalars(
                select(MonitoringJob.id)
                .where(claimable, ~busy)
                .order_by(MonitoringJob.available_at, MonitoringJob.created_at)
                .limit(5)
            ).all()
            for job_id in candidates:
                changed = session.execute(
                    update(MonitoringJob)
                    .where(MonitoringJob.id == job_id, claimable, ~busy)
                    .values(
                        status="running",
                        lease_token=token,
                        lease_until=now
                        + timedelta(seconds=self.settings.monitoring_job_lease_seconds),
                        attempts=MonitoringJob.attempts + 1,
                        updated_at=now,
                    )
                    .execution_options(synchronize_session=False)
                ).rowcount
                session.commit()
                if not changed:
                    continue
                job = session.get(MonitoringJob, job_id)
                if job.attempts > job.max_attempts:
                    self._fail(session, job, now, "max_attempts_exceeded")
                    continue
                # The evaluation reads the latest data, so other queued triggers for the same
                # monitor are coalesced instead of producing duplicate evaluations.
                session.execute(
                    update(MonitoringJob)
                    .where(
                        MonitoringJob.monitor_id == job.monitor_id,
                        MonitoringJob.status == "pending",
                        MonitoringJob.id != job.id,
                        MonitoringJob.available_at <= now,
                    )
                    .values(status="skipped", outcome="coalesced", updated_at=now)
                )
                session.commit()
                return job_id, token
        return None

    def _fail(self, session, job, now, code):
        job.status, job.lease_until, job.lease_token = "failed", None, None
        job.last_error, job.outcome, job.updated_at = code[:80], "failed", now
        monitor = session.get(MonitoredRecommendation, job.monitor_id)
        if monitor is not None and monitor.status == "active":
            monitor.consecutive_failures += 1
            monitor.next_check_at = now + timedelta(minutes=monitor.check_interval_minutes)
            add_event(
                session,
                monitor,
                "check_failed",
                "A monitoring check could not complete after retries. The current "
                "recommendation is unchanged; the next periodic check will try again.",
                {"attempts": job.attempts},
                job_id=job.id,
                now=now,
            )
        session.commit()

    # ------------------------------------------------------------------ processing

    async def process(self, job_id, token):
        try:
            outcome = await Evaluator(self.app).evaluate(job_id)
        except Exception as exc:
            now = now_utc()
            logger.warning("Monitoring evaluation failed", extra={"error_type": type(exc).__name__})
            try:
                with self.factory() as session:
                    job = session.get(MonitoringJob, job_id)
                    if job is None or job.lease_token != token:
                        return "lost_lease"
                    if job.attempts >= job.max_attempts:
                        self._fail(session, job, now, type(exc).__name__)
                        return "failed"
                    job.status, job.lease_until, job.lease_token = "pending", None, None
                    job.available_at = now + timedelta(seconds=30 * 2 ** (job.attempts - 1))
                    job.last_error, job.updated_at = type(exc).__name__[:80], now
                    session.commit()
                    return "retry_scheduled"
            except SQLAlchemyError:
                return "storage_unavailable"  # Lease expiry lets a later tick recover the job.
        with self.factory() as session:
            job = session.get(MonitoringJob, job_id)
            if job is None or job.lease_token != token:
                return outcome
            job.status = "skipped" if outcome.startswith(("skipped", "discarded")) else "succeeded"
            job.outcome, job.lease_until, job.lease_token = outcome[:40], None, None
            job.updated_at = now_utc()
            session.commit()
        return outcome

    async def run_once(self) -> dict:
        """One durable tick: expire, detect relevant changes, schedule fallback, process jobs."""
        now = now_utc()
        with self.factory() as session:
            expired = self.expire_due(session, now)
            changed = enqueue_price_changes(session, self.settings, None, now)
            periodic = self.schedule_periodic(session, now)
            deadlines = notify_deadlines(session, self.settings, now=now)
        outcomes = []
        for _ in range(self.batch_limit):
            claimed = self.claim(now_utc())
            if claimed is None:
                break
            outcomes.append(await self.process(*claimed))
        return {
            "expired": expired,
            "price_jobs": changed,
            "periodic_jobs": periodic,
            "deadline_notifications": deadlines,
            "outcomes": outcomes,
        }

    async def run_forever(self, stop: asyncio.Event):
        while not stop.is_set():
            # Each tick gets its own correlation ID, and a heartbeat for the readiness check.
            token = request_id_var.set(new_request_id("worker-"))
            try:
                await self.run_once()
                self.app.state.worker_heartbeat = now_utc()
            except Exception as exc:  # Storage outage: keep the loop alive and retry later.
                logger.warning(
                    "Monitoring worker tick failed", extra={"error_type": type(exc).__name__}
                )
            finally:
                request_id_var.reset(token)
            try:
                await asyncio.wait_for(stop.wait(), timeout=self.settings.monitoring_poll_seconds)
            except TimeoutError:
                pass


async def run_worker(application):
    """Request-triggered tick; claims are atomic so it is safe beside the background loop."""
    try:
        await MonitoringWorker(application).run_once()
    except Exception as exc:
        logger.warning("Monitoring tick failed", extra={"error_type": type(exc).__name__})


async def main(once: bool = True):  # pragma: no cover - CLI entry point
    from app.main import create_app

    application = create_app()
    worker = MonitoringWorker(application)
    try:
        if once:
            print(await worker.run_once())
        else:
            await worker.run_forever(asyncio.Event())
    finally:
        application.state.engine.dispose()


if __name__ == "__main__":  # pragma: no cover
    import sys

    asyncio.run(main(once="--loop" not in sys.argv))
