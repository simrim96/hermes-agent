"""Regression tests for kanban.max_in_progress_per_model.

The per-profile cap starves every profile that shares ONE busy inference
server: two profiles both pinned to the same remote model still queue
behind each other at the model level. This cap counts running workers by
resolved ``provider/model`` key so tasks on DIFFERENT models can run in
parallel while tasks sharing a model serialize at the cap.
"""
from __future__ import annotations

import os
import sys
import tempfile

import pytest


@pytest.fixture()
def isolated_kanban_home_with_profiles(monkeypatch):
    """Spin up a fresh HERMES_HOME with kanban DB + alpha/beta profiles."""
    test_home = tempfile.mkdtemp(prefix="kanban_per_model_cap_test_")
    for prof in ("alpha", "beta", "default"):
        os.makedirs(os.path.join(test_home, "profiles", prof), exist_ok=True)
        with open(os.path.join(test_home, "profiles", prof, "config.yaml"), "w") as fh:
            fh.write("{}\n")  # identity marker: a bare dir is not a profile
    monkeypatch.setenv("HERMES_HOME", test_home)
    for mod in list(sys.modules.keys()):
        if mod.startswith("hermes_cli") or mod.startswith("hermes_state") or mod == "hermes_constants":
            del sys.modules[mod]
    from hermes_cli import kanban_db
    from hermes_cli import kanban_db_dispatch
    # The module purge above discards the conftest's memory-sample neutralizer;
    # re-apply it so the host's live memory pressure cannot cap this tick.
    monkeypatch.setattr(kanban_db_dispatch, "_system_memory_sample", dict)
    yield kanban_db


def _fake_spawn(*args, **kwargs):
    return 12345


def _make_task(kb, conn, title, assignee, provider, model):
    task_id = kb.create_task(conn, title=title, assignee=assignee)
    with conn:
        conn.execute(
            "UPDATE tasks SET model_override = ?, provider_override = ? WHERE id = ?",
            (model, provider, task_id),
        )
    return task_id


def test_same_model_serializes_different_models_parallel(isolated_kanban_home_with_profiles):
    """cap=1: one worker per model. Two tasks on p1/m1 → only one spawns;
    a task on p2/m2 dispatches in parallel on the same tick."""
    kb = isolated_kanban_home_with_profiles
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli import kanban_db_dispatch as kbd
    with kbc.connect_closing() as conn:
        kb.create_board(slug="default", name="Test")
        _make_task(kb, conn, "a1", "alpha", "p1", "m1")
        _make_task(kb, conn, "a2", "alpha", "p1", "m1")
        _make_task(kb, conn, "b1", "beta", "p2", "m2")
    with kbc.connect_closing() as conn:
        res = kbd.dispatch_once(
            conn, spawn_fn=_fake_spawn, dry_run=True,
            max_in_progress_per_model=1,
        )
    spawn_assignees = sorted(s[1] for s in res.spawned)
    assert spawn_assignees == ["alpha", "beta"], res.spawned
    capped = res.skipped_per_model_capped
    assert len(capped) == 1 and capped[0][1] == "p1/m1", capped


def test_cap_none_is_disabled(isolated_kanban_home_with_profiles):
    """max_in_progress_per_model unset (None) → no per-model gating at all."""
    kb = isolated_kanban_home_with_profiles
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli import kanban_db_dispatch as kbd
    with kbc.connect_closing() as conn:
        kb.create_board(slug="default", name="Test")
        for i in range(3):
            _make_task(kb, conn, f"a{i}", "alpha", "p1", "m1")
    with kbc.connect_closing() as conn:
        res = kbd.dispatch_once(conn, spawn_fn=_fake_spawn, dry_run=True)
    assert len(res.spawned) == 3
    assert res.skipped_per_model_capped == []


def test_cap_counts_running_workers_on_other_boards(isolated_kanban_home_with_profiles):
    """The budget is host-wide: a task RUNNING on another board with the
    same model key consumes this board's per-model budget."""
    kb = isolated_kanban_home_with_profiles
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli import kanban_db_dispatch as kbd
    kb.create_board(slug="other", name="Other")
    with kbc.connect_closing(board="other") as conn:
        tid = _make_task(kb, conn, "running-other", "alpha", "p1", "m1")
        with conn:
            conn.execute(
                "UPDATE tasks SET status = 'running', worker_pid = 4242 WHERE id = ?",
                (tid,),
            )
    with kbc.connect_closing() as conn:
        kb.create_board(slug="default", name="Test")
        _make_task(kb, conn, "a1", "alpha", "p1", "m1")
        _make_task(kb, conn, "b1", "beta", "p2", "m2")
    with kbc.connect_closing() as conn:
        res = kbd.dispatch_once(
            conn, spawn_fn=_fake_spawn, dry_run=True,
            max_in_progress_per_model=1,
        )
    spawn_assignees = [s[1] for s in res.spawned]
    assert spawn_assignees == ["beta"], res.spawned
    capped = res.skipped_per_model_capped
    assert len(capped) == 1 and capped[0][1] == "p1/m1", capped


def test_model_key_includes_provider(isolated_kanban_home_with_profiles):
    """Same model name on different providers = different keys = parallel."""
    kb = isolated_kanban_home_with_profiles
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli import kanban_db_dispatch as kbd
    with kbc.connect_closing() as conn:
        kb.create_board(slug="default", name="Test")
        _make_task(kb, conn, "a1", "alpha", "p1", "m1")
        _make_task(kb, conn, "b1", "beta", "p2", "m1")
    with kbc.connect_closing() as conn:
        res = kbd.dispatch_once(
            conn, spawn_fn=_fake_spawn, dry_run=True,
            max_in_progress_per_model=1,
        )
    spawn_assignees = sorted(s[1] for s in res.spawned)
    assert spawn_assignees == ["alpha", "beta"], res.spawned
    assert res.skipped_per_model_capped == []
