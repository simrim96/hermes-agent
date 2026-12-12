"""Slim worker-context rendering (``build_worker_context``): identical crash
attempts merge into one ``xN`` marker line, only the newest attempt renders in
full, and comments / parent results are slimmed to ``_CTX_SLIM_CHARS`` with a
``hermes kanban show`` pointer for the full text.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _add_run(conn, task_id, outcome, *, error=None, summary=None, profile="trench", started=None):
    ts = started if started is not None else int(time.time())
    conn.execute(
        "INSERT INTO task_runs (task_id, profile, step_key, status, outcome, "
        "summary, error, metadata, started_at, ended_at) VALUES (?, ?, NULL, ?, ?, ?, ?, NULL, ?, ?)",
        (task_id, profile, outcome, outcome, summary, error, ts, ts + 60),
    )
    conn.commit()


def test_prior_attempts_merge_identical_crashes(kanban_home):
    conn = kbc.connect()
    try:
        task_id = kb.create_task(conn, title="crashy")
        long_err = "boom: " + "x" * 900
        t0 = int(time.time()) - 10 * 3600
        for i in range(6):  # identical crash wave
            _add_run(conn, task_id, "crashed", error=long_err, started=t0 + i * 600)
        _add_run(conn, task_id, "timed_out", error="stuck on tests", started=t0 + 4000)
        _add_run(conn, task_id, "completed", summary="final report " + "y" * 300, started=t0 + 5000)
        ctx = kb.build_worker_context(conn, task_id, slim=True)
        # The crash wave collapses to one merged marker line.
        assert "(x6 identical)" in ctx
        assert "- Attempt 1-6 — crashed" in ctx
        # Older attempts are one-line markers; only the newest renders in full.
        assert "- Attempt 7 — timed_out" in ctx
        assert ctx.count("### Attempt") == 1
        assert "### Attempt 8 — completed" in ctx
        assert "final report" in ctx
        # The 900-char error never reaches the prompt verbatim.
        assert long_err not in ctx
    finally:
        conn.close()


def test_comments_slimmed_with_pointer(kanban_home):
    conn = kbc.connect()
    try:
        task_id = kb.create_task(conn, title="chatty")
        big = "note: " + "z" * 1200
        kb.add_comment(conn, task_id, "worker-a", big)
        kb.add_comment(conn, task_id, "worker-b", "short note")
        conn.commit()
        ctx = kb.build_worker_context(conn, task_id, slim=True)
        assert f"hermes kanban show {task_id}" in ctx  # pointer for the full thread
        assert big not in ctx
        assert "short note" in ctx
    finally:
        conn.close()


def test_parent_result_slimmed_with_pointer(kanban_home):
    conn = kbc.connect()
    try:
        parent = kb.create_task(conn, title="parent")
        conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (parent,))
        conn.commit()
        _add_run(conn, parent, "completed", summary="handoff: " + "w" * 1500)
        child = kb.create_task(conn, title="child", parents=[parent])
        ctx = kb.build_worker_context(conn, child, slim=True)
        assert "## Parent task results" in ctx
        assert f"hermes kanban show {parent}" in ctx
        assert "handoff: " + "w" * 600 not in ctx
    finally:
        conn.close()