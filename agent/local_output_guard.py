"""Local (site) patch: recover Qwen-native XML tool calls from ``content`` and strip CJK noise.

Why: Qwen-family models emit their native function-call dialect as *text* whenever the tool
schema is not part of the request ``tools`` array — most often for deferred/on-demand tools
(``session_search``, ``process_manage``, ``kanban_schedule``, ``cronjob_manage``), which Hermes
advertises only as prose::

    <tool_call>
    <function=session_search>
    <parameter=query>
    rpg-chat TODO
    </parameter>
    </function>
    </tool_call>

Hermes parses only ``<tool_call>{json}</tool_call>`` (``agent/acp_openai_bridge.py``), so that
block used to be printed verbatim and the turn executed nothing. Here it becomes a real
``ToolCall`` when the name is a loaded tool; otherwise it is replaced by a one-line steer note.

Second patch: strip stray CJK / kana / hangul characters from assistant output (Italian-only
sessions), outside fenced code and inline code, so leftovers like ``da初始化`` become ``da``.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

logger = logging.getLogger(__name__)

# CJK punctuation, hiragana/katakana, ext-A, unified ideographs, compatibility, fullwidth,
# hangul syllables.
_CJK_RE = re.compile(
    "[\u3000-\u303f\u3040-\u30ff\u31f0-\u31ff\u3400-\u4dbf\u4e00-\u9fff"
    "\uf900-\ufaff\uff00-\uffef\uac00-\ud7af]+"
)

_TOOL_CALL_BLOCK_RE = re.compile(r"<tool_call>\s*(.*?)\s*</tool_call>", re.DOTALL)
_FUNC_RE = re.compile(r"<function=([A-Za-z0-9_.:\-]+)>\s*(.*?)\s*</function>", re.DOTALL)
_PARAM_RE = re.compile(r"<parameter=([A-Za-z0-9_.:\-]+)>\s*(.*?)\s*</parameter>", re.DOTALL)

_FENCE_RE = re.compile(r"(```.*?```|`[^`\n]*`)", re.DOTALL)

_OPENERS = ("<tool_call", "<function=")


def strip_cjk(text: str) -> str:
    """Drop CJK/kana/hangul runs outside code spans; collapse the spaces they leave behind."""
    if not text or not _CJK_RE.search(text):
        return text
    out: list[str] = []
    for idx, chunk in enumerate(_FENCE_RE.split(text)):
        if idx % 2:  # code span: leave untouched
            out.append(chunk)
            continue
        cleaned = _CJK_RE.sub("", chunk)
        cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
        cleaned = re.sub(r" +([,.;:!?)\]])", r"\1", cleaned)
        out.append(cleaned)
    return "".join(out)


def _parse_block(body: str) -> tuple[str, dict[str, Any]] | None:
    m = _FUNC_RE.search(body)
    if not m:
        return None
    name = m.group(1).strip()
    args: dict[str, Any] = {}
    for pm in _PARAM_RE.finditer(m.group(2)):
        key, raw = pm.group(1).strip(), pm.group(2).strip()
        if raw.startswith(("{", "[")):
            try:
                args[key] = json.loads(raw)
                continue
            except Exception:
                pass
        elif re.fullmatch(r"-?\d+", raw):
            args[key] = int(raw)
            continue
        elif re.fullmatch(r"-?\d*\.\d+", raw):
            args[key] = float(raw)
            continue
        elif raw in ("true", "false"):
            args[key] = raw == "true"
            continue
        args[key] = raw
    return name, args


def extract_xml_tool_calls(text: str) -> tuple[list[tuple[str, dict[str, Any]]], str]:
    """``(calls, cleaned_text)``: pull the Qwen XML dialect out of ``text``."""
    if not isinstance(text, str) or "<function=" not in text:
        return [], text
    calls: list[tuple[str, dict[str, Any]]] = []
    spans: list[tuple[int, int]] = []
    for block in _TOOL_CALL_BLOCK_RE.finditer(text):
        parsed = _parse_block(block.group(1))
        spans.append((block.start(), block.end()))
        if parsed:
            calls.append(parsed)
    if not spans:  # bare <function=…></function> without the wrapper
        for m in _FUNC_RE.finditer(text):
            parsed = _parse_block(m.group(0))
            spans.append((m.start(), m.end()))
            if parsed:
                calls.append(parsed)
    cleaned = text
    for start, end in sorted(spans, reverse=True):
        cleaned = cleaned[:start] + cleaned[end:]
    return calls, cleaned.strip()


def postprocess_assistant_message(agent: Any, msg: Any) -> Any:
    """Sanitize one normalized assistant message in place and return it."""
    if msg is None:
        return msg

    content = getattr(msg, "content", None)
    if isinstance(content, str) and content:
        calls, cleaned = extract_xml_tool_calls(content)
        if calls:
            valid = set(getattr(agent, "valid_tool_names", None) or ())
            try:
                from agent.transports.types import ToolCall

                built: list[Any] = []
                rejected: list[str] = []
                for name, args in calls:
                    if name in valid:
                        built.append(
                            ToolCall(
                                id=None,
                                name=name,
                                arguments=json.dumps(args, ensure_ascii=False),
                            )
                        )
                    else:
                        rejected.append(name)
                if built:
                    existing = list(getattr(msg, "tool_calls", None) or [])
                    msg.tool_calls = existing + built
                    if getattr(msg, "finish_reason", None) in (None, "", "stop", "length"):
                        msg.finish_reason = "tool_calls"
                    agent._local_xml_toolcalls_recovered = (
                        int(getattr(agent, "_local_xml_toolcalls_recovered", 0) or 0) + len(built)
                    )
                    logger.info(
                        "local patch: recovered %d XML tool call(s) from content: %s",
                        len(built), ", ".join(c.name for c in built),
                    )
                if rejected:
                    cleaned = (
                        (cleaned + "\n" if cleaned else "")
                        + "[tool non disponibile in questa sessione: "
                        + ", ".join(sorted(set(rejected)))
                        + " — usa tool_describe/tool_call]"
                    )
            except Exception:
                pass
        content = strip_cjk(cleaned)
        msg.content = content

    reasoning = getattr(msg, "reasoning", None)
    if isinstance(reasoning, str) and reasoning:
        msg.reasoning = strip_cjk(reasoning)
    return msg


class ToolCallTextScrubber:
    """Stateful stream scrubber: hides ``<tool_call>…</tool_call>`` text and CJK runs.

    Delta-safe (tags split across chunks are held back), and inert inside fenced code so a
    reply that *discusses* Hermes tool-call syntax is not eaten.
    """

    _TAIL = 16

    def __init__(self) -> None:
        self._hold = ""
        self._inside = False
        self._fence = False

    def reset(self) -> None:
        self._hold = ""
        self._inside = False
        self._fence = False

    def flush(self) -> str:
        """Return any held text that is not part of a tool-call block (end of stream)."""
        tail = "" if self._inside else self._hold
        self._hold = ""
        self._inside = False
        return strip_cjk(tail)

    def feed(self, text: str) -> str:
        if not isinstance(text, str) or not text:
            return ""
        self._hold += text
        out: list[str] = []
        while True:
            if self._inside:
                end = self._hold.find("</tool_call>")
                if end < 0:
                    self._hold = self._hold[-self._TAIL :]
                    break
                self._inside = False
                self._hold = self._hold[end + len("</tool_call>") :]
                continue
            if self._fence:
                out.append(self._hold)
                self._hold = ""
                break
            found = [(self._hold.find(t), t) for t in _OPENERS]
            found = [(i, t) for i, t in found if i >= 0]
            if not found:
                keep = 0
                for opener in _OPENERS:
                    for k in range(1, len(opener)):
                        if self._hold.endswith(opener[:k]):
                            keep = max(keep, k)
                cut = len(self._hold) - keep
                out.append(self._hold[:cut])
                self._hold = self._hold[cut:]
                break
            start, _ = min(found)
            out.append(self._hold[:start])
            self._hold = self._hold[start:]
            self._inside = True
        visible = "".join(out)
        if not visible:
            return ""
        if visible.count("```") % 2:
            self._fence = not self._fence
        return strip_cjk(visible) if not self._fence else visible
