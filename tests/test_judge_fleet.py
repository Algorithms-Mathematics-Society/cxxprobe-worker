"""The judging controller's queue arithmetic.

`judge_fleet.py` is a deploy script rather than a package module, so it is
loaded by path. The behaviour under test is the one that failed in a live
round: sizing read a single queue while the API published contest work to
another, so a full queue scored as idle and no judge ever launched.
"""

from __future__ import annotations

import importlib.util
import math
import sys
from pathlib import Path

import pytest

FLEET = Path(__file__).resolve().parents[1] / "deploy" / "judge_fleet.py"


def load(monkeypatch: pytest.MonkeyPatch, **env: str):
    for key in ("JUDGE_QUEUE", "JUDGE_QUEUES"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    spec = importlib.util.spec_from_file_location(f"judge_fleet_{len(env)}_{id(env)}", FLEET)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_default_covers_every_queue_a_worker_drains(monkeypatch):
    fleet = load(monkeypatch)
    names = [q.rsplit("/", 1)[-1] for q in fleet.QUEUES]
    # config/spot.yaml: queue_url + priority_queue_url. Sizing must see both,
    # and the priority queue is where the API puts contest submissions.
    # cp-judge shares the hosts, so its pair sizes the same fleet.
    assert names == ["submission-submit", "submission-evaluation", "cp-submit", "cp-evaluation"]


def test_backlog_sums_across_queues(monkeypatch):
    fleet = load(monkeypatch)
    seen: list[str] = []

    def fake_aws(*args, **kwargs):
        url = args[args.index("--queue-url") + 1]
        seen.append(url.rsplit("/", 1)[-1])
        return {
            "submission-submit": "3 1",
            "submission-evaluation": "4 2",
            "cp-submit": "2 0",
            "cp-evaluation": "1 1",
        }[seen[-1]]

    monkeypatch.setattr(fleet, "aws", fake_aws)
    assert fleet.backlog() == (10, 4)
    assert seen == ["submission-submit", "submission-evaluation", "cp-submit", "cp-evaluation"]


def test_work_on_the_priority_queue_alone_still_scales(monkeypatch):
    """The exact live failure: only the priority queue holds anything."""
    fleet = load(monkeypatch)
    monkeypatch.setattr(
        fleet,
        "aws",
        lambda *a, **_: (
            "3 0" if a[a.index("--queue-url") + 1].endswith("submission-submit") else "0 0"
        ),
    )
    waiting, inflight = fleet.backlog()
    assert (waiting, inflight) == (3, 0)
    # Any backlog at all must ask for an instance, or nothing ever launches.
    assert math.ceil(waiting / fleet.BACKLOG_PER_INSTANCE) >= 1


def test_single_queue_override_is_still_honoured(monkeypatch):
    url = "https://sqs.ap-south-1.amazonaws.com/1/only-this-one"
    fleet = load(monkeypatch, JUDGE_QUEUE=url)
    assert list(fleet.QUEUES) == [url]
    assert fleet.QUEUE.endswith("only-this-one")


def test_explicit_queue_set_overrides_the_default(monkeypatch):
    fleet = load(monkeypatch, JUDGE_QUEUES=" https://q/a , https://q/b ")
    assert list(fleet.QUEUES) == ["https://q/a", "https://q/b"]


def test_per_queue_depths_are_reported_separately(monkeypatch):
    """A total alone hid which queue held the backlog; status must say."""
    fleet = load(monkeypatch)
    monkeypatch.setattr(
        fleet,
        "aws",
        lambda *a, **_: "5 0" if a[a.index("--queue-url") + 1].endswith("submit") else "0 0",
    )
    assert fleet.queue_depths() == {
        "submission-submit": (5, 0),
        "submission-evaluation": (0, 0),
        "cp-submit": (5, 0),
        "cp-evaluation": (0, 0),
    }


def test_idle_queue_keeps_a_judge_warm(monkeypatch):
    """Scaling to a true zero made the next submission wait a ~90 s boot."""
    fleet = load(monkeypatch)
    assert fleet.MIN_INSTANCES >= 1
    monkeypatch.setattr(fleet, "aws", lambda *_a, **_: "0 0")
    waiting, inflight = fleet.backlog()
    assert (waiting, inflight) == (0, 0)
    wanted = max(
        math.ceil(waiting / fleet.BACKLOG_PER_INSTANCE) if waiting else 0,
        fleet.MIN_INSTANCES,
    )
    assert wanted == fleet.MIN_INSTANCES


def test_the_floor_can_be_lowered_between_contests(monkeypatch):
    fleet = load(monkeypatch, JUDGE_MIN_INSTANCES="0")
    assert fleet.MIN_INSTANCES == 0


def test_a_real_backlog_still_scales_above_the_floor(monkeypatch):
    fleet = load(monkeypatch)
    monkeypatch.setattr(fleet, "aws", lambda *_a, **_: "60 0")
    waiting, _ = fleet.backlog()
    wanted = max(math.ceil(waiting / fleet.BACKLOG_PER_INSTANCE), fleet.MIN_INSTANCES)
    assert wanted == math.ceil(240 / fleet.BACKLOG_PER_INSTANCE) > fleet.MIN_INSTANCES
