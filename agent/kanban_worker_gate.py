"""Kanban worker guidance: compose it for the dispatcher-owned worker and profile-gate it.

Local patch, moved out of agent/agent_init.py to keep that module inside its line cap.
Leaf workers never decompose cards (kanban_create is forbidden to them by the Do NOT
lines): the Orchestrator mode section would ride every one of their calls as dead
weight. Root-owner profiles -- the configured kanban.orchestrator_profile plus
kanban.root_guidance_profiles (e.g. claude, root of royal-bank planning cards) --
keep the full guidance.
"""

import logging

logger = logging.getLogger(__name__)


def apply_kanban_worker_guidance(agent) -> None:
    """Set ``agent._kanban_worker_guidance``; session-static for the dispatcher-owned worker only.

    Profiles may expose kanban_show interactively, and children/cron runs inherit the
    env var, without owning a task.
    """
    from agent.delegation_context import owned_kanban_task
    from agent.prompt_builder import KANBAN_GUIDANCE, kanban_handoff_block

    agent._kanban_worker_guidance = (
        KANBAN_GUIDANCE + kanban_handoff_block()
        if owned_kanban_task() and "kanban_show" in agent.valid_tool_names
        else ""
    )
    if not agent._kanban_worker_guidance:
        return
    try:
        from hermes_cli.config import load_config_readonly as _kb_cfg

        _kb = (_kb_cfg() or {}).get("kanban", {}) or {}
        _root_profiles = {str(_kb.get("orchestrator_profile") or "orchestrator")}
        _root_profiles.update(str(p) for p in (_kb.get("root_guidance_profiles") or []))
        from hermes_constants import get_hermes_home, profile_name_for_home

        _prof = profile_name_for_home(get_hermes_home())
        if _prof and _prof not in _root_profiles:
            from agent.prompt_builder import strip_kanban_orchestrator_mode

            agent._kanban_worker_guidance = strip_kanban_orchestrator_mode(
                agent._kanban_worker_guidance
            )
    except Exception:
        logger.exception("kanban profile gate failed; keeping full worker guidance")