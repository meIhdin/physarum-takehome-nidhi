"""J1: the three tests to demand before trusting a `depends_on` scheduler.

The AI suggestion was: "add a depends_on list to each task and run a function every minute that scans
all tasks and starts any whose dependencies are COMPLETED."

The system under test is `update2_extend/e1_dependencies.py`. Its `reconcile_pending` is the
"every-minute scan"; `on_released` is the "start the task" side effect (in AWS: the orchestrator invoke).
A task is started if and only if `on_released` is called for it.

  1. Two overlapping scans must start B exactly once.
  2. A dead upstream (failed / cancelled / timed out / PR closed unmerged) must never start B, and
     B must end in a terminal state instead of waiting forever.
  3. A cycle (A -> B -> A) must be rejected before anything is saved.

The last test is a control: the naive check-then-act scheduler fails the Test 1 scenario, which shows
the harness can actually catch the bug.
"""

from __future__ import annotations

import threading
from typing import Callable

import pytest

import e1_dependencies as e1

REPO = "acme/app"
USER = "u1"


# --------------------------------------------------------------------------- helpers


def make_task(task_id: str, status: e1.TaskStatus = e1.TaskStatus.RUNNING, **fields) -> e1.TaskRecord:
    return e1.TaskRecord(
        task_id=task_id,
        user_id=USER,
        repo=REPO,
        task_description=f"task {task_id}",
        status=status,
        branch_name=f"bgagent/{task_id}",
        **fields,
    )


def submit(store: e1.InMemoryTaskStore, task_id: str, depends_on: list[str], **fields) -> e1.TaskRecord:
    req = e1.SubmitRequest(repo=REPO, task_description=f"task {task_id}", depends_on=depends_on, **fields)
    return e1.submit_task(store, req, user_id=USER, task_id=task_id)


def tick(store: e1.TaskStore, started: list[e1.TaskRecord]) -> list[e1.AdvanceResult]:
    """One run of the scheduled scan. Anything it starts is appended to `started`."""
    return e1.reconcile_pending(store, on_released=started.append)


def stored_ids(store: e1.InMemoryTaskStore) -> set[str]:
    return set(store._items)


class RacingStore(e1.InMemoryTaskStore):
    """Forces two scans to both read B as PENDING before either one writes.

    Without this, a thread can finish before the other starts and the test would pass by luck.
    """

    def __init__(self) -> None:
        super().__init__()
        self.armed = False
        self._barrier = threading.Barrier(2, timeout=5)

    def get(self, task_id: str):
        record = super().get(task_id)
        if self.armed and task_id == "B" and record and record.status == e1.TaskStatus.PENDING_DEPENDENCY:
            self._barrier.wait()
        return record


def run_concurrently(*fns: Callable[[], object]) -> list[object]:
    results: list[object] = [None] * len(fns)
    errors: list[BaseException] = []

    def worker(i: int, fn: Callable[[], object]) -> None:
        try:
            results[i] = fn()
        except BaseException as exc:  # surface worker failures in the main thread
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i, fn)) for i, fn in enumerate(fns)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert not errors, errors
    assert not any(t.is_alive() for t in threads), "a scan hung"
    return results


def completed_a_and_pending_b() -> tuple[RacingStore, list[e1.TaskRecord]]:
    store = RacingStore()
    store.put_new(make_task("A"))
    submit(store, "B", ["A"])
    assert store.get("B").status == e1.TaskStatus.PENDING_DEPENDENCY
    store.force_update("A", status=e1.TaskStatus.COMPLETED, build_passed=True)
    return store, []


# --------------------------------------------------------------------------- Test 1


def test_j1_1_two_concurrent_scans_start_b_exactly_once():
    store, started = completed_a_and_pending_b()
    store.armed = True  # both scans now read B as PENDING before either writes

    scans = run_concurrently(lambda: tick(store, started), lambda: tick(store, started))
    store.armed = False

    outcomes = sorted(r.outcome.value for scan in scans for r in scan)
    assert [t.task_id for t in started] == ["B"], "B was started more than once (or not at all)"
    assert outcomes == [e1.Outcome.LOST_RACE.value, e1.Outcome.RELEASED.value]
    b = store.get("B")
    assert b.status == e1.TaskStatus.SUBMITTED
    assert b.version == 1  # created at v0; exactly one release write landed

    # The next minute's scan finds nothing left to start.
    tick(store, started)
    assert len(started) == 1


# --------------------------------------------------------------------------- Test 2

DEAD_UPSTREAM = {
    "failed": (e1.ReleasePolicy.TESTS_GREEN, {"status": e1.TaskStatus.FAILED}),
    "cancelled": (e1.ReleasePolicy.TESTS_GREEN, {"status": e1.TaskStatus.CANCELLED}),
    "timed_out": (e1.ReleasePolicy.TESTS_GREEN, {"status": e1.TaskStatus.TIMED_OUT}),
    "pr_closed_unmerged_task_completed": (
        e1.ReleasePolicy.MERGED,
        {"status": e1.TaskStatus.COMPLETED, "pr_url": "https://github.com/acme/app/pull/7", "pr_state": "closed"},
    ),
    "pr_closed_unmerged_task_still_running": (
        e1.ReleasePolicy.MERGED,
        {"status": e1.TaskStatus.RUNNING, "pr_url": "https://github.com/acme/app/pull/7", "pr_state": "closed"},
    ),
}


@pytest.mark.parametrize("policy,a_update", DEAD_UPSTREAM.values(), ids=DEAD_UPSTREAM.keys())
def test_j1_2_dead_upstream_never_starts_b_and_b_does_not_hang(policy, a_update):
    store = e1.InMemoryTaskStore()
    started: list[e1.TaskRecord] = []
    store.put_new(make_task("A"))
    submit(store, "B", ["A"], release_policy=policy)
    submit(store, "C", ["B"], release_policy=policy)  # downstream of B: must not hang either

    store.force_update("A", **a_update)
    tick(store, started)

    assert started == [], "a task was started on top of a dead upstream"
    for task_id in ("B", "C"):
        task = store.get(task_id)
        assert task.status == e1.TaskStatus.FAILED, f"{task_id} is {task.status.value}, should be failed"
        assert task.failure_reason == "dependency_failed"
        assert task.error_message  # tells the user why
    assert store.list_pending() == [], "tasks are stuck in PENDING_DEPENDENCY"

    # Later scans leave the failed tasks alone.
    assert tick(store, started) == []
    assert started == []


# --------------------------------------------------------------------------- Test 3


def _batch(edges: dict[str, list[str]]) -> Callable[[e1.InMemoryTaskStore], None]:
    def run(store: e1.InMemoryTaskStore) -> None:
        requests = {
            key: e1.SubmitRequest(repo=REPO, task_description=f"task {key}", depends_on=deps)
            for key, deps in edges.items()
        }
        e1.submit_batch(store, requests, user_id=USER)

    return run


def _self_loop(store: e1.InMemoryTaskStore) -> None:
    submit(store, "A", ["A"])


def _seed_b_pointing_at_a(store: e1.InMemoryTaskStore) -> None:
    # B already exists and (e.g. edited later) points at A; now A is submitted pointing at B.
    store.put_new(make_task("B", e1.TaskStatus.PENDING_DEPENDENCY, depends_on=["A"]))


def _submit_a_depending_on_b(store: e1.InMemoryTaskStore) -> None:
    submit(store, "A", ["B"])


def _nothing(store: e1.InMemoryTaskStore) -> None:
    pass


CYCLES = {
    "a_b_a": (_nothing, _batch({"a": ["b"], "b": ["a"]})),
    "a_b_c_a": (_nothing, _batch({"a": ["b"], "b": ["c"], "c": ["a"]})),
    "self_loop": (_nothing, _self_loop),
    "through_stored_task": (_seed_b_pointing_at_a, _submit_a_depending_on_b),
}


@pytest.mark.parametrize("seed,attempt", CYCLES.values(), ids=CYCLES.keys())
def test_j1_3_cycles_are_rejected_before_saving(seed, attempt):
    store = e1.InMemoryTaskStore()
    seed(store)
    saved_before = stored_ids(store)

    with pytest.raises(e1.CycleError, match="cycle"):
        attempt(store)

    assert stored_ids(store) == saved_before, "a rejected request left records behind"


# --------------------------------------------------------------------------- control


def test_j1_control_naive_check_then_act_scheduler_double_starts():
    """The suggested design as literally written: read deps, check COMPLETED, then start. No conditional write."""
    store, started = completed_a_and_pending_b()
    barrier = threading.Barrier(2, timeout=5)

    def naive_scan() -> None:
        for task in store.list_pending():
            deps = [store.get(d) for d in task.depends_on]
            if all(d.status == e1.TaskStatus.COMPLETED for d in deps):
                barrier.wait()  # both scans have now decided "start B"
                store.force_update(task.task_id, status=e1.TaskStatus.SUBMITTED)
                started.append(task)

    run_concurrently(naive_scan, naive_scan)

    assert [t.task_id for t in started] == ["B", "B"]
