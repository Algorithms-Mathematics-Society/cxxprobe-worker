from __future__ import annotations

import threading
import time
from pathlib import Path

from cxxprobe_worker.app import build_application
from cxxprobe_worker.config import WorkerConfig
from cxxprobe_worker.daemon import Worker
from cxxprobe_worker.jobs import Job, JobResult, JobStatus
from cxxprobe_worker.monitoring import HealthReporter, Metrics
from cxxprobe_worker.queue import LocalJobQueue


class StubExecutor:
    """Records what it was asked to run and returns a scripted outcome."""

    def __init__(self, status: JobStatus = JobStatus.SUCCEEDED, delay: float = 0.0) -> None:
        self.status = status
        self.delay = delay
        self.seen: list[str] = []
        self._lock = threading.Lock()

    def execute(self, job: Job) -> JobResult:
        if self.delay:
            time.sleep(self.delay)
        with self._lock:
            self.seen.append(job.job_id)
        return JobResult(job_id=job.job_id, status=self.status)


class CrashingExecutor:
    def execute(self, job: Job) -> JobResult:
        raise RuntimeError("executor exploded")


def make_worker(
    config: WorkerConfig, queue: LocalJobQueue, executor, logger, control_plane=None
) -> Worker:
    metrics = Metrics()
    return Worker(
        config,
        queue,
        executor,
        logger,
        metrics,
        HealthReporter(None, "w", metrics),
        control_plane=control_plane,
    )


def publish(queue: LocalJobQueue, tmp_path: Path, count: int) -> None:
    for i in range(count):
        queue.publish(
            Job(
                job_id=f"job-{i}",
                package_path=str(tmp_path / "pkg"),
                submission_path=str(tmp_path / "sub.cpp"),
            )
        )


def test_run_once_on_empty_queue_returns_none(config, job_queue, logger):
    worker = make_worker(config, job_queue, StubExecutor(), logger)
    assert worker.run_once() is None


def test_run_once_processes_and_completes_a_job(config, job_queue, logger, tmp_path):
    publish(job_queue, tmp_path, 1)
    executor = StubExecutor()
    worker = make_worker(config, job_queue, executor, logger)

    result = worker.run_once()
    assert result is not None
    assert result.ok
    assert executor.seen == ["job-0"]
    assert job_queue.depth() == 0
    assert job_queue.inflight_count() == 0


def test_retryable_result_returns_the_job_to_the_queue(config, job_queue, logger, tmp_path):
    publish(job_queue, tmp_path, 1)
    worker = make_worker(config, job_queue, StubExecutor(JobStatus.RETRYABLE), logger)

    worker.run_once()
    assert job_queue.depth() == 1


def test_failed_result_does_not_return_the_job_to_the_queue(config, job_queue, logger, tmp_path):
    # A permanently-broken job must leave the queue, or it poisons the worker
    # forever.
    publish(job_queue, tmp_path, 1)
    worker = make_worker(config, job_queue, StubExecutor(JobStatus.FAILED), logger)

    worker.run_once()
    assert job_queue.depth() == 0
    assert job_queue.inflight_count() == 0


def test_run_stops_after_max_jobs(config, job_queue, logger, tmp_path):
    publish(job_queue, tmp_path, 5)
    config = config.model_copy(update={"max_jobs": 3})
    executor = StubExecutor()
    worker = make_worker(config, job_queue, executor, logger)

    assert worker.run() == 3
    assert len(executor.seen) == 3
    assert job_queue.depth() == 2


def test_run_drains_the_queue_then_keeps_polling_until_stopped(config, job_queue, logger, tmp_path):
    publish(job_queue, tmp_path, 2)
    executor = StubExecutor()
    worker = make_worker(config, job_queue, executor, logger)

    thread = threading.Thread(target=worker.run)
    thread.start()
    deadline = time.monotonic() + 5
    while len(executor.seen) < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    worker.request_stop()
    thread.join(timeout=5)

    assert not thread.is_alive()
    assert sorted(executor.seen) == ["job-0", "job-1"]


def test_request_stop_before_run_returns_immediately(config, job_queue, logger, tmp_path):
    publish(job_queue, tmp_path, 3)
    worker = make_worker(config, job_queue, StubExecutor(), logger)
    worker.request_stop()
    assert worker.run() == 0
    assert job_queue.depth() == 3


def test_a_crashing_executor_releases_the_job_and_keeps_the_worker_alive(
    config, job_queue, logger, tmp_path
):
    publish(job_queue, tmp_path, 1)
    worker = make_worker(config, job_queue, CrashingExecutor(), logger)
    config = config.model_copy(update={"max_jobs": 1})

    worker._config = config
    assert worker.run() == 1
    # Released, not lost: an executor bug shouldn't silently drop work.
    assert job_queue.depth() == 1
    assert worker.metrics.get("jobs_crashed") == 1


def test_concurrency_runs_jobs_in_parallel(config, job_queue, logger, tmp_path):
    publish(job_queue, tmp_path, 4)
    config = config.model_copy(update={"concurrency": 4, "max_jobs": 4})
    executor = StubExecutor(delay=0.15)
    worker = make_worker(config, job_queue, executor, logger)

    started = time.monotonic()
    worker.run()
    elapsed = time.monotonic() - started

    assert len(executor.seen) == 4
    # Serially this is 0.6s; in parallel it should be well under that.
    assert elapsed < 0.45, f"took {elapsed:.2f}s — jobs did not overlap"


def test_metrics_count_outcomes(config, job_queue, logger, tmp_path):
    publish(job_queue, tmp_path, 2)
    config = config.model_copy(update={"max_jobs": 2})
    worker = make_worker(config, job_queue, StubExecutor(), logger)
    worker.run()

    assert worker.metrics.get("jobs_claimed") == 2
    assert worker.metrics.get("jobs_succeeded") == 2


def test_build_application_wires_everything_together(config):
    app = build_application(config)
    assert app.worker is not None
    assert app.queue is not None
    assert app.storage is not None
    assert app.executor is not None


class RecordingControlPlane:
    """Stands in for ams-api and records what the daemon reported."""

    def __init__(self, deliver: bool = True) -> None:
        self.deliver = deliver
        self.published: list[JobResult] = []
        self.registered = False
        self.registrations = 0
        self.heartbeats: list[int] = []
        self.health: list[tuple[str, str]] = []

    @property
    def enabled(self) -> bool:
        return True

    def register(self, hostname: str, version: str = "") -> str | None:
        self.registered = True
        self.registrations += 1
        return "worker-uid"

    def heartbeat(
        self,
        running_jobs: int = 0,
        cpu_percent: int = 0,
        memory_percent: int = 0,
        health: str = "ok",
        health_reason: str = "",
    ) -> None:
        self.heartbeats.append(running_jobs)
        self.health.append((health, health_reason))

    def publish_result(self, result: JobResult) -> bool:
        self.published.append(result)
        return self.deliver


def test_a_judged_job_is_reported_to_the_control_plane(config, job_queue, logger, tmp_path):
    """The whole point of the worker: the verdict must leave the machine.

    Without this the job is judged, the queue message is deleted, and the
    submission stays 'queued' for ever with nobody the wiser.
    """
    control_plane = RecordingControlPlane()
    worker = make_worker(config, job_queue, StubExecutor(), logger, control_plane)
    publish(job_queue, tmp_path, 1)
    worker.run_once()

    assert [r.job_id for r in control_plane.published] == ["job-0"]
    assert job_queue.depth() == 0


def test_an_undeliverable_verdict_keeps_the_job_on_the_queue(config, job_queue, logger, tmp_path):
    """Losing a verdict is worse than judging twice — nothing detects the loss."""
    control_plane = RecordingControlPlane(deliver=False)
    worker = make_worker(config, job_queue, StubExecutor(), logger, control_plane)
    publish(job_queue, tmp_path, 1)
    worker.run_once()

    assert len(control_plane.published) == 1
    assert job_queue.depth() == 1, "the message must survive a failed report"


def test_a_retryable_job_is_retried_until_its_last_delivery(config, job_queue, logger, tmp_path):
    control_plane = RecordingControlPlane()
    worker = make_worker(
        config, job_queue, StubExecutor(JobStatus.RETRYABLE), logger, control_plane
    )
    publish(job_queue, tmp_path, 1)

    for _ in range(config.queue.max_delivery_attempts - 1):
        worker.run_once()

    assert job_queue.depth() == 1
    assert all(r.status is JobStatus.RETRYABLE for r in control_plane.published)


def test_the_last_delivery_reports_a_failure_instead_of_dead_lettering(
    config, job_queue, logger, tmp_path
):
    """Released on its last delivery, a job dead-letters and nobody ever
    reports it, so its submission shows "queued" for ever. The last attempt
    must report a failure, so the candidate gets a verdict."""
    control_plane = RecordingControlPlane()
    worker = make_worker(
        config, job_queue, StubExecutor(JobStatus.RETRYABLE), logger, control_plane
    )
    publish(job_queue, tmp_path, 1)

    for _ in range(config.queue.max_delivery_attempts):
        worker.run_once()

    last = control_plane.published[-1]
    assert last.status is JobStatus.FAILED
    assert last.error is not None
    assert "after 5 attempts" in last.error
    assert last.report is None, "a gave-up job must report SE, never a penalised verdict"
    assert job_queue.depth() == 0
    assert job_queue.dead_letter_count() == 0
    assert worker.metrics.get("jobs_gave_up") == 1


class FailsToRegisterOnce(RecordingControlPlane):
    """Registration refused the first time, as when the API is still booting."""

    def register(self, hostname: str, version: str = "") -> str | None:
        self.registrations += 1
        if self.registrations == 1:
            return None
        self.registered = True
        return "worker-uid"


def test_the_worker_says_it_is_alive(config, job_queue, logger, tmp_path):
    """`heartbeat` was implemented on the client and served by the API for
    months, but absent from the protocol the daemon depends on — so nothing
    ever called it, and every worker read as offline however much it judged.
    """
    control_plane = RecordingControlPlane()
    worker = make_worker(config, job_queue, StubExecutor(), logger, control_plane)
    worker.run_once()
    assert control_plane.heartbeats, "the worker never checked in"


def test_registration_is_retried_when_the_api_was_not_up_yet(config, job_queue, logger, tmp_path):
    """systemd starts the worker and the API together, so a first
    `Connection refused` is ordinary. It used to be permanent: the worker
    stayed unregistered for the life of the process — still judging, still
    reporting verdicts, absent from the fleet inventory. One production
    worker sat like that for 54 days.
    """
    control_plane = FailsToRegisterOnce()
    worker = make_worker(config, job_queue, StubExecutor(), logger, control_plane)
    worker.run_once()
    assert control_plane.registrations == 1 and not control_plane.registered

    worker.run_once()
    assert control_plane.registrations >= 2, "gave up after the first refusal"
    assert control_plane.registered


def test_a_bencher_gives_up_on_a_noisy_job_after_max_noisy_attempts(
    config, job_queue, logger, tmp_path
):
    bencher = config.model_copy(update={"role": "bencher"})
    bencher.bench.max_noisy_attempts = 2
    control_plane = RecordingControlPlane()
    worker = make_worker(
        bencher, job_queue, StubExecutor(JobStatus.RETRYABLE), logger, control_plane
    )
    job_queue.publish(
        Job(
            job_id="b",
            job_type="benchmark",
            project_slug="order-desk",
            package_path="p",
            parts={"a": "a.cpp"},
            team_id="t",
            revision="r",
            revision_seq=1,
            benchmark_input="i",
        )
    )

    worker.run_once()
    assert job_queue.depth() == 1
    worker.run_once()

    last = control_plane.published[-1]
    assert last.status is JobStatus.FAILED
    assert "after 2 attempts" in (last.error or "")
    assert job_queue.depth() == 0
