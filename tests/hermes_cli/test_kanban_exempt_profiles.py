"""Regression tests for kanban.max_in_progress_exempt_profiles (local patch).

Profiles listed there (e.g. claude on the Anthropic API) must not count
against kanban.max_in_progress / kanban.max_spawn, and must still be
dispatchable when the global cap is reached.
"""
import sqlite3

from hermes_cli import kanban_db_dispatch as d


def _conn_with(rows):
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE tasks (id TEXT, assignee TEXT, status TEXT, "
        "claim_lock TEXT, priority INT, created_at TEXT, "
        "model_override TEXT, provider_override TEXT)"
    )
    conn.executemany("INSERT INTO tasks VALUES (?,?,?,?,?,?,?,?)", rows)
    return conn


def _row(tid, assignee, status="running"):
    return (tid, assignee, status, None, 0, "", None, None)


def test_count_running_tasks_exclude(monkeypatch):
    monkeypatch.setattr(d, "_exempt_profiles", lambda: frozenset({"claude"}))
    conn = _conn_with([_row("t1", "trench"), _row("t2", "claude")])
    assert d.count_running_tasks(conn) == 2
    assert d.count_running_tasks(conn, ("claude",)) == 1


def test_cap_reached_still_allows_exempt(monkeypatch):
    monkeypatch.setattr(d, "_exempt_profiles", lambda: frozenset({"claude"}))
    monkeypatch.setattr(
        d, "count_running_tasks_other_boards", lambda board=None, exclude=(): 0)
    conn = _conn_with([_row("t1", "trench")])
    result = d.DispatchResult()
    may_spawn, budget = d._tick_spawn_budget(
        conn, result, max_spawn=None, max_in_progress=1, board=None)
    assert may_spawn is True
    assert budget == 0


def test_cap_reached_blocks_without_exempt(monkeypatch):
    monkeypatch.setattr(d, "_exempt_profiles", lambda: frozenset())
    monkeypatch.setattr(
        d, "count_running_tasks_other_boards", lambda board=None, exclude=(): 0)
    conn = _conn_with([_row("t1", "trench")])
    result = d.DispatchResult()
    may_spawn, budget = d._tick_spawn_budget(
        conn, result, max_spawn=None, max_in_progress=1, board=None)
    assert may_spawn is False
    assert budget is None


def test_exempt_does_not_consume_budget(monkeypatch):
    monkeypatch.setattr(d, "_exempt_profiles", lambda: frozenset({"claude"}))
    monkeypatch.setattr(
        d, "count_running_tasks_other_boards", lambda board=None, exclude=(): 0)
    conn = _conn_with([_row("t1", "trench"), _row("t2", "claude")])
    result = d.DispatchResult()
    may_spawn, budget = d._tick_spawn_budget(
        conn, result, max_spawn=None, max_in_progress=2, board=None)
    assert may_spawn is True
    assert budget == 1  # claude excluded -> only trench counts