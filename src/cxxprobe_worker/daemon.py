"""The poll loop.

Claim a job, run it, complete or release it, repeat. Everything interesting
lives in the collaborators — this file is only responsible for *when* work
happens and for stopping cleanly.

Graceful shutdown means: stop claiming new jobs, let in-flight ones finish,
then exit. Killing a job mid-judge would leave the queue's lease to expire
and the job to be redone anyway, so there is nothing to gain by being
abrupt.
"""

from __future__ import annotations

import signal
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from types import FrameType

from pydantic import ValidationError

from cxxprobe_worker import __version__
from cxxprobe_worker.bench import Calibrator
from cxxprobe_worker.config import WorkerConfig
from cxxprobe_worker.control_plane import IControlPlane
from cxxprobe_worker.delivery import DeliveryState, ResultDelivery
from cxxprobe_worker.executor import JobExecutor
from cxxprobe_worker.jobs import JobResult, JobStatus
from cxxprobe_worker.monitoring import HealthReporter, Logger, Metrics
from cxxprobe_worker.queue import IJobQueue, Lease, QueueError
from cxxprobe_worker.storage import IArtifactStorage, StorageError


class Worker:
    """Owns the poll loop and the pool of job threads."""

    def __init__(
        self,
        config: WorkerConfig,
        queue: IJobQueue,
        executor: JobExecutor,
        logger: Logger,
        metrics: Metrics,
        health: HealthReporter,
        control_plane: IControlPlane | None = None,
        storage: IArtifactStorage | None = None,
        calibrator: Calibrator | None = None,
    ) -> None:
        self._config = config
        self._queue = queue
        self._executor = executor
        self._log = logger
        self._metrics = metrics
        self._health = health
        self._control_plane = control_plane
        self._delivery = (
            ResultDelivery(config, storage, queue, control_plane, logger)
            if storage is not None and control_plane is not None
            else None
        )
        if config.result_delivery_enabled and self._delivery is None:
            raise ValueError("durable result delivery requires storage and a control plane")
        self._calibrator = calibrator
        self._stopping = threading.Event()
        self._jobs_claimed = 0
        # Monotonic; -inf so the first check-in always fires.
        self._last_check_in = float("-inf")
        self._unhealthy_streak = 0

    @property
    def metrics(self) -> Metrics:
        return self._metrics

    def request_stop(self) -> None:
        """Ask the loop to finish its in-flight work and return."""
        if not self._stopping.is_set():
            self._log.info("worker.stopping")
        self._stopping.set()

    def install_signal_handlers(self) -> None:
        def handler(signum: int, _frame: FrameType | None) -> None:
            self._log.info("worker.signal", signal=signal.Signals(signum).name)
            self.request_stop()

        signal.signal(signal.SIGINT, handler)
        signal.signal(signal.SIGTERM, handler)

    def _should_claim_more(self) -> bool:
        if self._stopping.is_set():
            return False
        cap = self._config.max_jobs
        return cap is None or self._jobs_claimed < cap

    def _give_up_if_last_delivery(self, lease: Lease, result: JobResult) -> JobResult:
        """On the final delivery, turn "retry" into a reported failure.

        A retryable job released on its last delivery goes to the dead-letter
        queue, and no worker ever reports it. Its submission then shows
        "queued" for ever: the candidate can't tell it failed, and nothing
        alerts anyone. Reporting a failure instead gives them a System Error
        they can resubmit after, and the worker's error text is on the job row
        for whoever investigates. If a later rejudge succeeds, `apply_result`
        replaces it, because only COMPLETED is final.
        """
        if not result.should_retry:
            return result
        limit = self._config.queue.max_delivery_attempts
        if self._config.role == "bencher":
            limit = min(limit, self._config.bench.max_noisy_attempts)
        if lease.delivery_attempt < limit:
            return result
        self._log.error(
            "job.gave_up",
            job_id=result.job_id,
            attempts=lease.delivery_attempt,
            error=result.error,
        )
        self._metrics.incr("jobs_gave_up")
        # The report is dropped so the verdict is SE. A report from a broken
        # host can look like a compile error, and CE carries a penalty.
        return result.model_copy(
            update={
                "status": JobStatus.FAILED,
                "report": None,
                "error": (
                    f"no worker could judge this after {lease.delivery_attempt} attempts: "
                    f"{result.error or '(no detail)'}"
                ),
            }
        )

    def _handle_result(self, lease: Lease, result: JobResult) -> None:
        """Complete or release a job based on how it ended.

        Only RETRYABLE goes back on the queue. A FAILED job is permanently
        broken and would fail identically forever; a SUCCEEDED job is done
        regardless of what verdict the submission earned.

        The verdict is reported *before* the message is deleted, and a failure
        to report releases the message instead of completing it. A submission
        that was judged but whose verdict was lost stays "queued" for ever and
        nothing ever notices — strictly worse than judging it twice.
        """
        result = self._give_up_if_last_delivery(lease, result)

        delivered = True
        if self._control_plane is not None:
            delivered = self._control_plane.publish_result(result)

        try:
            if result.should_retry or not delivered:
                self._queue.release(lease)
                self._metrics.incr("jobs_retried")
            else:
                self._queue.complete(lease)
                self._metrics.incr("jobs_succeeded" if result.ok else "jobs_failed")
        except QueueError as exc:
            # The job ran; we just can't record that. The lease will expire
            # and it will be redone — at-least-once is the contract.
            self._log.error("queue.finalize_failed", job_id=result.job_id, error=str(exc))

    def _process_lease(self, lease: Lease) -> JobResult | None:
        delivery = self._delivery
        plane = self._control_plane
        marker = "delivery" in lease.job.metadata
        readable = (
            delivery is not None
            and plane is not None
            and plane.enabled
            and lease.job.attempt_token is not None
        )
        produce = self._config.result_delivery_enabled and readable
        # This guard is unconditional: rollback/malformed markers must never
        # accidentally enter the executor or be acknowledged.
        if marker and (not readable or delivery is None):
            self._log.error("result.delivery_disabled", job_id=lease.job.job_id)
            return None
        try:
            if marker and delivery is not None:
                state = DeliveryState.model_validate(lease.job.metadata["delivery"])
                envelope = delivery.load(lease.job, state.artifact)
                return delivery.deliver(lease, state.artifact, envelope)
            if readable and delivery is not None:
                cached = delivery.find(lease.job)
                if cached is not None:
                    return delivery.deliver(lease, *cached)

            result = self._executor.execute(lease.job).model_copy(
                update={"attempt_token": lease.job.attempt_token}
            )
            # Into the health file's counters beside the job totals, so whether
            # the cache did anything during a round is answerable afterwards.
            if result.package_cache == "hit":
                self._metrics.incr("package_cache_hits")
            elif result.package_cache == "miss":
                self._metrics.incr("package_cache_misses")
            result = self._give_up_if_last_delivery(lease, result)
            if produce and delivery is not None and not result.should_retry:
                artifact, envelope = delivery.persist(lease, result)
                delivery.deliver(lease, artifact, envelope)
                return result
            self._handle_result(lease, result)
        except (StorageError, QueueError, ValidationError) as exc:
            # No acknowledgement or immediate release. Visibility/redrive is
            # the backstop; an absent/unreadable envelope must never cause judging.
            self._log.error(
                "result.delivery_failed",
                job_id=lease.job.job_id,
                attempt_token=lease.job.attempt_token,
                error=str(exc),
            )
            if lease.delivery_attempt >= self._config.queue.max_delivery_attempts:
                self._log.error(
                    "result.recovery_required",
                    job_id=lease.job.job_id,
                    attempt_token=lease.job.attempt_token,
                    delivery=lease.job.metadata.get("delivery"),
                    error=str(exc),
                )
            return None
        else:
            return result

    def _misrouted(self, lease: Lease) -> bool:
        """A judge never times and a bencher never judges. A job for the
        other role goes back on the queue untouched, for a worker that can
        run it; the queues should keep them apart in the first place."""
        is_bench = lease.job.job_type == "benchmark"
        if is_bench == (self._config.role == "bencher"):
            return False
        self._log.error(
            "job.misrouted",
            job_id=lease.job.job_id,
            job_type=lease.job.job_type,
            role=self._config.role,
        )
        try:
            self._queue.release(lease)
        except QueueError as exc:
            self._log.error("queue.finalize_failed", job_id=lease.job.job_id, error=str(exc))
        self._metrics.incr("jobs_misrouted")
        self._sleep_between_polls()
        return True

    def _healthy_to_claim(self) -> bool:
        """A bencher whose calibration has drifted stops claiming, says why
        in its health file, and re-checks on the calibration schedule."""
        if self._calibrator is None:
            return True
        now = time.monotonic()
        if self._calibrator.due(now):
            self._calibrator.run(now)
        if self._calibrator.state.ok:
            self._unhealthy_streak = 0
            return True
        reason = self._calibrator.state.reason
        self._health.write(f"unhealthy: {reason}")
        self._metrics.incr("calibration_refusals")
        self._log.warning("bencher.unhealthy", reason=reason, streak=self._unhealthy_streak)
        # Exponential from the poll interval, capped; the exponent is clamped
        # so a long outage cannot overflow the float.
        poll = self._config.queue.poll_interval_seconds
        cap = self._config.bench.unhealthy_backoff_max_seconds
        wait = min(poll * 2 ** min(self._unhealthy_streak, 30), cap)
        self._unhealthy_streak += 1
        self._stopping.wait(wait)
        return False

    def _run_one(self, lease: Lease) -> None:
        if self._misrouted(lease):
            return
        try:
            self._process_lease(lease)
        except Exception as exc:  # a job must never take the worker down
            self._log.error("job.crashed", job_id=lease.job.job_id, error=str(exc))
            # A result-only message is never sent back into execution.
            try:
                self._queue.release(lease)
            except QueueError as queue_exc:
                self._log.error(
                    "queue.finalize_failed", job_id=lease.job.job_id, error=str(queue_exc)
                )
            self._metrics.incr("jobs_crashed")

    def _check_in(self, running_jobs: int, *, force: bool = False) -> None:
        """Tell the control plane this worker is alive, at most every interval.

        Registration is retried here rather than only at startup. The worker
        is often up before the API is — systemd starts both — and a single
        `Connection refused` used to leave it permanently unregistered:
        still judging, still reporting verdicts, but absent from the fleet
        inventory for the life of the process. One production worker sat
        like that for 54 days.
        """
        plane = self._control_plane
        if plane is None or not plane.enabled:
            return
        now = time.monotonic()
        interval = self._config.control_plane.heartbeat_seconds
        if not force and now - self._last_check_in < interval:
            return
        self._last_check_in = now
        if not plane.registered:
            plane.register(hostname=self._config.worker_id, version=__version__)
        # Judges have no calibrator and always report "ok".
        state = self._calibrator.state if self._calibrator is not None else None
        bad = state is not None and not state.ok
        plane.heartbeat(
            running_jobs=running_jobs,
            health="unhealthy" if bad else "ok",
            health_reason=state.reason if state is not None and bad else "",
        )

    def run(self) -> int:
        """Poll until stopped or ``max_jobs`` is reached. Returns jobs processed."""
        self._check_in(0, force=True)

        self._log.info(
            "worker.start",
            worker_id=self._config.worker_id,
            environment=self._config.environment,
            concurrency=self._config.concurrency,
            max_jobs=self._config.max_jobs,
        )
        self._health.write("running")

        processed = 0
        pending: set[Future[None]] = set()
        with ThreadPoolExecutor(max_workers=self._config.concurrency) as pool:
            while self._should_claim_more():
                pending = {f for f in pending if not f.done()}
                if len(pending) >= self._config.concurrency:
                    time.sleep(min(self._config.queue.poll_interval_seconds, 0.05))
                    continue

                if not self._healthy_to_claim():
                    continue

                try:
                    lease = self._queue.claim()
                except QueueError as exc:
                    # The queue itself is unreachable. Back off rather than
                    # spinning — this is usually a transient mount problem.
                    self._log.error("queue.claim_failed", error=str(exc))
                    self._sleep_between_polls()
                    continue

                self._check_in(len(pending))

                if lease is None:
                    self._health.write("idle")
                    self._sleep_between_polls()
                    continue

                self._jobs_claimed += 1
                processed += 1
                self._metrics.incr("jobs_claimed")
                pending.add(pool.submit(self._run_one, lease))
                self._health.write("running")

            # Exiting the `with` joins the pool, which is exactly the
            # "let in-flight jobs finish" half of graceful shutdown.
            if pending:
                self._log.info("worker.draining", in_flight=len(pending))

        self._health.write("stopped")
        self._log.info("worker.stop", jobs_processed=processed, **self._metrics.snapshot())
        return processed

    def run_once(self) -> JobResult | None:
        """Claim and run at most one job, then return. Used by ``--once``."""
        self._check_in(0, force=True)
        if not self._healthy_to_claim():
            return None
        try:
            lease = self._queue.claim()
        except QueueError as exc:
            self._log.error("queue.claim_failed", error=str(exc))
            return None
        if lease is None:
            return None

        self._metrics.incr("jobs_claimed")
        if self._misrouted(lease):
            return None
        return self._process_lease(lease)

    def _sleep_between_polls(self) -> None:
        # Waiting on the stop event rather than sleeping flat means SIGTERM
        # is honoured immediately instead of after the full poll interval.
        self._stopping.wait(self._config.queue.poll_interval_seconds)
