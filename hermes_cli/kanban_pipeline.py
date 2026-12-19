"""LOCAL PATCH: per-board deterministic triage pipeline.

Enabled only when the board's ``board.json`` has a ``pipeline`` object; every
other board keeps the stock decomposer behaviour. The LLM decomposer still
plans the work (implementation cards, optional plan card), but the parts that
must never be left to a model are enforced here:

- roster restricted to ``pipeline.assignees`` (default = first entry);
- implementation cards chained linearly (one shared checkout, no races);
- every non-plan card ends with a same-card review handoff to ``reviewer``;
- a final ``git-ops`` card (branch + push + MR) appended after all others;
- children forced onto ``pipeline.workspace`` and preloaded ``pipeline.skills``;
- ``serialize``: a new graph waits for every still-open earlier root;
- root reassigned to ``pipeline.root_assignee`` with a verify-only wake note.

board.json example::

    "pipeline": {
      "guidance_file": "decompose.md",
      "assignees": ["coder", "claude"],
      "reviewer": "reviewer",
      "git_ops": "git-ops",
      "root_assignee": "orchestrator",
      "workspace": {"kind": "dir", "path": "/abs/repo"},
      "skills": ["power-spin-board"],
      "serialize": true,
      "target_branch": "fix/some-branch",
      "branch_prefix": "fix/",
      "ship": true
    }
"""

from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

_PLAN_RE = re.compile(r"^\s*plan\b", re.IGNORECASE)
_BRANCH_RE = re.compile(r"^[a-z0-9][a-z0-9._/-]{2,80}$")


def load(board: str) -> Optional[dict]:
    """``pipeline`` dict for *board* (with ``_dir`` added), or None when off."""
    if not board:
        return None
    try:
        from hermes_cli import kanban_db as kb
        meta = kb.read_board_metadata(board) or {}
    except Exception:  # health: allow BLE001 -- unreadable board metadata = pipeline off; dispatch must never crash
        return None
    pipe = meta.get("pipeline")
    if not isinstance(pipe, dict) or not pipe.get("assignees"):
        return None
    pipe = dict(pipe)
    try:
        from hermes_cli import kanban_db as kb
        pipe["_dir"] = str(Path(kb.board_dir(board)))
    except Exception:  # health: allow BLE001 -- board_dir fallback keeps the pipeline alive on a transient DB error
        pipe["_dir"] = str(Path.home() / ".hermes" / "kanban" / "boards" / board)
    return pipe


def guidance(pipe: dict) -> str:
    name = pipe.get("guidance_file")
    if not name:
        return ""
    try:
        return (Path(pipe["_dir"]) / name).read_text(encoding="utf-8-sig").strip()
    except OSError as exc:
        logger.warning("pipeline: guidance file unreadable (%s)", exc)
        return ""


def filter_roster(pipe: dict, roster: list[dict], valid: set[str]) -> tuple[list[dict], set[str], str]:
    """Keep only pipeline assignees that exist; returns (roster, valid, default)."""
    allowed = [a for a in pipe.get("assignees", []) if a in valid]
    if not allowed:
        return roster, valid, ""
    return [r for r in roster if r["name"] in allowed], set(allowed), allowed[0]


def is_plan(child: dict) -> bool:
    return bool(_PLAN_RE.match(child.get("title") or ""))


def branch_name(pipe: dict, parsed: dict, root_id: str) -> str:
    prefix = pipe.get("branch_prefix") or "fix/"
    raw = str(parsed.get("branch") or "").strip().lower()
    if raw and not raw.startswith(prefix):
        raw = prefix + raw.split("/")[-1]
    if not _BRANCH_RE.match(raw or ""):
        raw = f"{prefix}ps-{root_id.removeprefix('t_')}"
    target = pipe.get("target_branch") or ""
    if raw == target or raw in ("main", "master"):
        raw = f"{prefix}ps-{root_id.removeprefix('t_')}"
    return raw


def _review_footer(pipe: dict) -> str:
    rv = pipe.get("reviewer") or "reviewer"
    return (
        "\n\nFinish: run the Gate, then kanban_request_review(reviewer=\"" + rv + "\", "
        "summary=<what changed>, metadata={\"changed_files\": [...], \"gate\": \"<last lines>\"}). "
        "Never kanban_complete this card yourself; never commit, branch or push (git-ops does)."
    )


_PLAN_FOOTER = (
    "\n\nFinish: kanban_complete(summary=<plan>, metadata={\"plan\": [steps with file:line], "
    "\"risks\": [...]}). Read-only: do not edit files, do not create cards."
)


def shape_children(pipe: dict, children: list[dict], parsed: dict, root_id: str,
                   root_title: str) -> list[dict]:
    """Linear chain of LLM cards + deterministic git-ops tail."""
    gitops = pipe.get("git_ops") or "git-ops"
    work = [c for c in children if c.get("assignee") != gitops]
    if not work:
        return []
    # Plan cards first, then implementation, each depending on the previous.
    work.sort(key=lambda c: 0 if is_plan(c) else 1)
    out: list[dict] = []
    for i, c in enumerate(work):
        c = dict(c)
        c["parents"] = [i - 1] if i else []
        c["body"] = (c.get("body") or "").rstrip() + (_PLAN_FOOTER if is_plan(c) else _review_footer(pipe))
        out.append(c)
    if pipe.get("ship", True) is False:
        # Ship suspended: changes stay uncommitted on the target branch for human testing.
        return out
    branch = branch_name(pipe, parsed, root_id)
    target = pipe.get("target_branch") or ""
    out.append({
        "title": f"Push {branch} and open MR to {target}"[:200],
        "assignee": gitops,
        "parents": [len(out) - 1],
        "body": (
            f"Root: {root_id} — {root_title}\n"
            f"Branch: {branch}\nTarget: {target}\n"
            "Follow skill power-spin-board section 'git-ops'. Commit ALL uncommitted changes of the "
            "chain in one Conventional Commit (message from the parents' review summaries), push, "
            "open the MR via GitLab API, switch back to the target branch with a clean tree.\n"
            "Gate: the MR web_url is printed and `git status --porcelain` is empty on the target branch."
        ),
    })
    return out


def finalize(conn, pipe: dict, root_id: str, child_ids: list[str]) -> None:
    """Post-insert: workspace, skills, root wake note, cross-graph serialization."""
    from hermes_cli.kanban_db import link_tasks, write_txn

    ws = pipe.get("workspace") or {}
    skills = pipe.get("skills") or None
    with write_txn(conn):
        for cid in child_ids:
            if ws.get("kind") and ws.get("path"):
                conn.execute(
                    "UPDATE tasks SET workspace_kind = ?, workspace_path = ? WHERE id = ?",
                    (ws["kind"], ws["path"], cid),
                )
            if skills:
                conn.execute("UPDATE tasks SET skills = ? WHERE id = ?", (json.dumps(skills), cid))
        note = (
            "\n\n---\nRoot wake (pipeline, ship suspended): all children are done and reviewed. Verify "
            "only: the changed files listed in the children's review summaries exist in the workspace "
            "(and, when the workspace is a git repo, `git status --porcelain --ignore-submodules=all` lists "
            "them on the target branch). Then kanban_block(kind=\"needs_input\", reason=\"READY "
            "FOR HUMAN TEST: <changed files + one-line summary per child>. Test, commit/push yourself, "
            "then complete this card.\"). Do NOT complete, edit, commit, push or create cards."
        ) if pipe.get("ship", True) is False else (
            "\n\n---\nRoot wake (pipeline): all children are done. Verify only: the git-ops child "
            "handoff has an MR web_url and the target branch tree is clean. Then kanban_complete("
            "summary=<MR url>). Do NOT redo, edit, commit or create cards. If the MR is missing, "
            "kanban_block(reason=...)."
        )
        root_as = pipe.get("root_assignee")
        if root_as:
            conn.execute("UPDATE tasks SET assignee = ?, body = coalesce(body,'') || ? WHERE id = ?",
                         (root_as, note, root_id))
        else:
            conn.execute("UPDATE tasks SET body = coalesce(body,'') || ? WHERE id = ?", (note, root_id))
        if ws.get("kind") and ws.get("path"):
            conn.execute("UPDATE tasks SET workspace_kind = ?, workspace_path = ? WHERE id = ?",
                         (ws["kind"], ws["path"], root_id))
    if not pipe.get("serialize") or not child_ids:
        _promote(conn)
        return
    # Earlier roots still open (decomposed, not terminal): first child waits for them.
    rows = conn.execute(
        "SELECT DISTINCT e.task_id FROM task_events e JOIN tasks t ON t.id = e.task_id "
        "WHERE e.kind = 'decomposed' AND t.id != ? AND t.status NOT IN ('done','archived')",
        (root_id,),
    ).fetchall()
    for (prev_root,) in rows:
        try:
            link_tasks(conn, prev_root, child_ids[0])
        except Exception as exc:  # health: allow BLE001 -- cycle/running guard: expected, logged, never fail the fan-out
            logger.warning("pipeline: serialize link %s -> %s failed: %s", prev_root, child_ids[0], exc)
    _promote(conn)


def _promote(conn) -> None:
    from hermes_cli.kanban_db import recompute_ready
    recompute_ready(conn)


def stamp() -> int:
    return int(time.time())
