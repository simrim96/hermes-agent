"""Worker-context rendering for ``build_worker_context``: the capped markdown sections a spawned
worker reads about its task (header, attachments, prior attempts, parent handoffs, role
history, comments).

Split out of ``hermes_cli.kanban_db``; origin-resident helpers are reached late-bound via
``_kb`` so monkeypatching ``kanban_db.<name>`` keeps working.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from typing import TYPE_CHECKING, Any, Optional

import hermes_cli.kanban_db as _kb

if TYPE_CHECKING:
    from hermes_cli.kanban_db import Attachment, Comment, Task

# Default rendering keeps fields whole until the complete context exceeds the
# tool-result limit. PR #1's explicit slim mode caps fields and points to the CLI.
_CTX_MAX_PRIOR_ATTEMPTS = 10      # most recent N prior runs shown in full
_CTX_FULL_ATTEMPTS = 1            # slim mode: newest N prior runs rendered in full
_CTX_MARKER_MAX = 30              # slim mode: max one-line markers for older attempts
_CTX_MAX_COMMENTS = 30            # most recent N comments shown in full
_CTX_MAX_FIELD_BYTES = 4 * 1024   # per summary/error/metadata/result
_CTX_MAX_BODY_BYTES = 8 * 1024    # per task.body (opening post)
_CTX_MAX_COMMENT_BYTES = 2 * 1024 # per comment
_CTX_FIELD_BYTES = _CTX_MAX_FIELD_BYTES
_CTX_BODY_BYTES = _CTX_MAX_BODY_BYTES
_CTX_SLIM_CHARS = 500             # slim comments/parent results before a pointer


def _relative_age(ts: Optional[int], now: Optional[int] = None) -> str:
    """``just now`` / ``18h ago`` / ``3d ago``; "" for a missing/invalid ts. An LLM
    reads a bare absolute timestamp as current fact — the relative age is what
    prompts a worker to re-verify stale sibling work."""
    try:
        ts = int(ts)
    except (TypeError, ValueError):
        return ""
    if now is None:
        now = int(time.time())
    delta = now - ts
    if delta < 60:  # includes negative = clock skew across machines; never claim "in the future"
        return "just now"
    if delta < 3600:
        return f"{delta // 60}m ago"
    if delta < 86400:
        return f"{delta // 3600}h ago"
    return f"{delta // 86400}d ago"


def _ctx_cap(s: Optional[str], task_id: str, capped: bool, limit: int = _CTX_MAX_FIELD_BYTES) -> str:
    """``s`` whole, or when the context is ``capped`` its first ``limit`` chars and how to get the rest:
    ``kanban_show`` returns the body, comments and runs of a task uncut."""
    if not s:
        return ""
    s = s.strip()
    if not capped or len(s) <= limit:
        return s
    return s[:limit] + f'… [truncated, {len(s) - limit} chars omitted; kanban_show(task_id="{task_id}") has the full text]'


def _ctx_cap_slim(s: Optional[str], limit: int = _CTX_FIELD_BYTES) -> str:
    """PR #1 slim mode: always cap long fields with a visible ellipsis."""
    if not s:
        return ""
    s = s.strip()
    if len(s) <= limit:
        return s
    return s[:limit] + f"… [truncated, {len(s) - limit} chars omitted]"


def _ctx_stamp(ts: int, now: int) -> str:
    """``YYYY-MM-DD HH:MM`` plus a relative age when one is available."""
    disp = time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))
    age = _relative_age(ts, now)
    return f"{disp}, {age}" if age else disp


def _ctx_metadata_line(metadata: Any, task_id: str, capped: bool, *, slim: bool = False) -> Optional[str]:
    if not metadata:
        return None
    try:
        text = json.dumps(metadata, ensure_ascii=False, sort_keys=True)
        value = _ctx_cap_slim(text) if slim else _ctx_cap(text, task_id, capped)
        return f"_metadata_: `{value}`"
    except Exception:
        return None


def _ctx_tail(items: list, cap: int, noun: str) -> tuple[list, Optional[str]]:
    """Keep the newest ``cap`` items; describe the omitted head, if any."""
    omitted = max(0, len(items) - cap)
    if not omitted:
        return items, None
    return items[-cap:], (
        f"_({omitted} earlier {noun}{'s' if omitted != 1 else ''} "
        f"omitted; showing most recent {cap})_"
    )


def _ctx_slim(text: Optional[str], limit: int, link: str) -> str:
    """Cap to ``limit`` chars; on truncation point at the full text via *link*."""
    t = (text or "").strip()
    if len(t) <= limit:
        return t
    return t[:limit].rstrip() + f"… [truncated, full text: `{link}`]"


def _ctx_header(lines: list[str], task: Task, capped: bool, *, slim: bool = False) -> None:
    lines.append(f"# Kanban task {task.id}: {task.title}")
    lines.append("")
    lines.append(f"Assignee: {task.assignee or '(unassigned)'}")
    lines.append(f"Status:   {task.status}")
    if task.tenant:
        lines.append(f"Tenant:   {task.tenant}")
    lines.append(f"Workspace: {task.workspace_kind} @ {task.workspace_path or '(unresolved)'}")
    if task.max_runtime_seconds is not None:
        terminal_timeout = _kb._worker_terminal_timeout_env(
            task.max_runtime_seconds, os.environ.get("TERMINAL_TIMEOUT"),
        )
        effective_terminal_timeout = terminal_timeout or os.environ.get("TERMINAL_TIMEOUT")
        lines.append(f"Max runtime: {task.max_runtime_seconds}s")
        if effective_terminal_timeout:
            lines.append(f"Terminal timeout: {effective_terminal_timeout}s")
    if task.branch_name:
        lines.append(f"Branch:   {task.branch_name}")
    lines.append("")
    if task.body and task.body.strip():
        lines.append("## Body")
        if slim:
            lines.append(_ctx_cap_slim(task.body, _CTX_BODY_BYTES))
        else:
            lines.append(_ctx_cap(task.body, task.id, capped, _CTX_MAX_BODY_BYTES))
        lines.append("")


def _ctx_attachments(lines: list[str], attachments: list[Attachment]) -> None:
    """Absolute on-disk paths so the worker's file tools read them directly
    (remote terminal backends need the attachments dir mounted)."""
    if not attachments:
        return
    lines.append("## Attachments")
    lines.append(
        "Files attached to this task. Read them with the file/terminal "
        "tools at the absolute paths below:"
    )
    for att in attachments:
        size_kb = max(1, (att.size + 1023) // 1024) if att.size else 0
        size_str = f", {size_kb} KB" if size_kb else ""
        ctype = f", {att.content_type}" if att.content_type else ""
        lines.append(f"- `{att.filename}`{ctype}{size_str} → `{att.stored_path}`")
    lines.append("")


def _ctx_prior_attempts(
    lines: list[str], conn: sqlite3.Connection, task_id: str, now: int, capped: bool, *, slim: bool = False
) -> None:
    """Closed runs on this task. Default: newest ten in full. Slim: only the
    newest run in full, with older consecutive failures grouped into markers."""
    all_prior = [r for r in _kb.list_runs(conn, task_id) if r.ended_at is not None]
    if not all_prior:
        return

    if slim:
        n_full = min(_CTX_FULL_ATTEMPTS, len(all_prior))
        if n_full:
            older, newest = all_prior[:-n_full], all_prior[-n_full:]
        else:
            older, newest = all_prior, []
        # Group consecutive older runs; identical non-completed failures merge.
        groups: list[tuple[Optional[tuple], list]] = []
        for run in older:
            outcome = run.outcome or run.status
            key = None if outcome == "completed" else (outcome or "", (run.error or "").strip())
            if key is not None and groups and groups[-1][0] == key:
                groups[-1][1].append(run)
            else:
                groups.append((key, [run]))
        shown, omitted_note = _ctx_tail(groups, _CTX_MARKER_MAX, "attempt group")
        lines.append("## Prior attempts on this task")
        if omitted_note:
            lines.append(omitted_note)
        num = 1 + sum(len(runs) for _, runs in groups[:len(groups) - len(shown)])
        for _, runs in shown:
            span = str(num) if len(runs) == 1 else f"{num}-{num + len(runs) - 1}"
            last = runs[-1]
            outcome = last.outcome or last.status
            head = (
                _kb._first_line(last.error, 160)
                or _kb._first_line(last.summary, 160)
                or "(no report)"
            )
            merged = f" (x{len(runs)} identical)" if len(runs) > 1 else ""
            lines.append(
                f"- Attempt {span} — {outcome} ({last.profile or '(unknown)'}, "
                f"{_ctx_stamp(runs[0].started_at, now)}): {head}{merged}"
            )
            num += len(runs)
        for run in newest:
            profile = run.profile or "(unknown)"
            outcome = run.outcome or run.status
            lines.append(
                f"### Attempt {num} — {outcome} ({profile}, {_ctx_stamp(run.started_at, now)})"
            )
            if run.summary and run.summary.strip():
                lines.append(_ctx_cap_slim(run.summary))
            if run.error and run.error.strip():
                lines.append(f"_error_: {_ctx_cap_slim(run.error)}")
            meta_line = _ctx_metadata_line(run.metadata, task_id, False, slim=True)
            if meta_line:
                lines.append(meta_line)
            lines.append("")
        return

    shown, omitted_note = _ctx_tail(all_prior, _CTX_MAX_PRIOR_ATTEMPTS, "attempt")
    if not shown:
        return
    first_shown_idx = len(all_prior) - len(shown) + 1
    lines.append("## Prior attempts on this task")
    if omitted_note:
        lines.append(omitted_note)
    for offset, run in enumerate(shown):
        profile = run.profile or "(unknown)"
        outcome = run.outcome or run.status
        lines.append(
            f"### Attempt {first_shown_idx + offset} — {outcome} ({profile}, {_ctx_stamp(run.started_at, now)})"
        )
        if run.summary and run.summary.strip():
            lines.append(_ctx_cap(run.summary, task_id, capped))
        if run.error and run.error.strip():
            lines.append(f"_error_: {_ctx_cap(run.error, task_id, capped)}")
        meta_line = _ctx_metadata_line(run.metadata, task_id, capped)
        if meta_line:
            lines.append(meta_line)
        lines.append("")


def _ctx_parent_results(
    lines: list[str], conn: sqlite3.Connection, task_id: str, now: int, capped: bool, *, slim: bool = False
) -> None:
    """Done-parent handoffs: newest ``completed`` run's summary+metadata,
    falling back to ``task.result`` for pre-runs-table data."""
    parent_rows = conn.execute(
        "SELECT parent_id FROM task_links WHERE child_id = ? ORDER BY parent_id", (task_id,),
    ).fetchall()
    wrote_header = False
    for pid in (r["parent_id"] for r in parent_rows):
        pt = _kb.get_task(conn, pid)
        if not pt or pt.status != "done":
            continue
        runs = [r for r in _kb.list_runs(conn, pid) if r.outcome == "completed"]
        runs.sort(key=lambda r: r.started_at, reverse=True)
        run = runs[0] if runs else None
        if not wrote_header:
            lines.append("## Parent task results")
            lines.append(
                "_Handoffs from upstream tasks, captured when each parent "
                "completed (see age below). These are point-in-time "
                "snapshots, not live state — if a result drives your "
                "current work and it's not recent, re-verify against the "
                "source before acting on it as current._"
            )
            wrote_header = True
        done_ts = run.ended_at if run is not None and run.ended_at else (pt.completed_at or None)
        age = _relative_age(done_ts, now)
        lines.append(f"### {pid}" + (f" (completed {age})" if age else ""))
        if run is not None and run.summary and run.summary.strip():
            value = run.summary
        elif pt.result:
            value = pt.result
        else:
            value = None
        if value:
            if slim:
                lines.append(_ctx_slim(value, _CTX_SLIM_CHARS, f"hermes kanban show {pid}"))
            else:
                lines.append(_ctx_cap(value, pid, capped))
        else:
            lines.append("(no result recorded)")
        meta_line = (
            _ctx_metadata_line(run.metadata, pid, capped, slim=slim) if run is not None else None
        )
        if meta_line:
            lines.append(meta_line)
        lines.append("")


def _ctx_role_history(lines: list[str], conn: sqlite3.Connection, task: Task, now: int) -> None:
    """The assignee's 5 most recent completed runs on OTHER tasks."""
    if not task.assignee:
        return
    role_rows = conn.execute(
        "SELECT t.id, t.title, r.summary, r.ended_at "
        "FROM task_runs r JOIN tasks t ON r.task_id = t.id "
        "WHERE r.profile = ? AND r.task_id != ? "
        "  AND r.outcome = 'completed' "
        "ORDER BY r.ended_at DESC LIMIT 5", (task.assignee, task.id),
    ).fetchall()
    if not role_rows:
        return
    lines.append(f"## Recent work by @{task.assignee}")
    for row in role_rows:
        first = _kb._first_line(row["summary"], 200) or "(no summary)"
        lines.append(
            f"- {row['id']} — {row['title']} ({_ctx_stamp(_kb._to_epoch(row['ended_at']) or 0, now)}): {first}"
        )
    lines.append("")


def _ctx_comments(
    lines: list[str], comments: list[Comment], task_id: str, now: int, capped: bool, *, slim: bool = False
) -> None:
    """Newest comments with the upstream anti-forgery framing. Slim mode adds
    a CLI pointer for the full thread instead of embedding long bodies."""
    shown, omitted_note = _ctx_tail(comments, _CTX_MAX_COMMENTS, "comment")
    if not shown:
        return
    lines.append("## Comment thread")
    if omitted_note:
        lines.append(omitted_note)
    for c in shown:
        safe_author = (c.author or "").replace("`", "")
        lines.append(f"comment from worker `{safe_author}` at {_ctx_stamp(c.created_at, now)}:")
        if slim:
            lines.append(_ctx_slim(c.body, _CTX_SLIM_CHARS, f"hermes kanban show {task_id}"))
        else:
            lines.append(_ctx_cap(c.body, task_id, capped, _CTX_MAX_COMMENT_BYTES))
        lines.append("")


def render_worker_context(
    conn: sqlite3.Connection, task: Task, *, compact: bool = False, slim: bool = False
) -> str:
    """Render upstream full/compact context, or PR #1's explicit slim context."""
    from tools.results import DEFAULT_RESULT_SIZE_CHARS
    now = int(time.time())

    def render(capped: bool) -> str:
        lines: list[str] = []
        _ctx_header(lines, task, capped, slim=slim)
        _ctx_attachments(lines, _kb.list_attachments(conn, task.id))
        _ctx_prior_attempts(lines, conn, task.id, now, capped, slim=slim)
        _ctx_parent_results(lines, conn, task.id, now, capped, slim=slim)
        _ctx_role_history(lines, conn, task, now)
        _ctx_comments(lines, _kb.list_comments(conn, task.id), task.id, now, capped, slim=slim)
        return "\n".join(lines).rstrip() + "\n"

    if slim:
        return render(capped=False)
    whole = "" if compact else render(capped=False)
    return whole if whole and len(whole) <= DEFAULT_RESULT_SIZE_CHARS else render(capped=True)
