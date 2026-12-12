"""The conversational assistant: a tool-use loop with a memory of the chat.

This is what the Chat view talks to. Unlike the one-shot planner (which turns a
request into a fixed plan and then reports a summary line), the assistant works
the way a person would expect an operator to work:

1. The user asks for something.
2. Claude decides which tool to call, the tool runs, and **the result goes
   back to Claude** so it can decide the next step — search a folder, read the
   file it found, open a page, read what is on it, and so on.
3. When nothing more needs doing, Claude writes the answer *from the results*:
   "Yes — `invoice_march.pdf` is in Downloads, 240 KB, modified yesterday."

Every tool call still goes through :meth:`ToolRegistry.execute`, so the
permission engine, the path sandbox, the domain allow-list and the audit trail
are exactly as strict as before. When the engine says an action needs
approval, the loop pauses, the UI shows an Approve / Deny card in the chat,
and the loop resumes with the user's decision. Nothing runs without it.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from pluto.ai.client import ClaudeClient
from pluto.core.exceptions import (
    ApprovalRequiredError,
    PlutoError,
    SecurityError,
    TaskCancelledError,
)
from pluto.core.logging_config import get_logger
from pluto.core.models import ApprovalRequest, ToolResult, new_id
from pluto.security.permissions import PermissionEngine
from pluto.security.secrets import redact, redact_mapping
from pluto.tools.registry import ToolContext, ToolRegistry

log = get_logger("agent.assistant")

#: Most characters of one tool result handed back to the model. Larger output
#: is truncated with a note, which keeps a long page or big folder listing from
#: blowing the context window.
MAX_TOOL_RESULT_CHARS = 24_000

#: Most characters of conversation kept in memory before the oldest exchanges
#: are dropped. A rough proxy for tokens; cheap and good enough.
MAX_HISTORY_CHARS = 160_000


@dataclass
class AssistantEvents:
    """Callbacks the UI can hook. All are optional and all may be called from
    a worker thread, so a GUI must marshal them onto its own thread."""

    on_status: Callable[[str], None] | None = None
    on_tool_started: Callable[[str, dict[str, Any]], None] | None = None
    on_tool_finished: Callable[[str, bool, str], None] | None = None
    on_approval_needed: Callable[[ApprovalRequest], None] | None = None
    on_approval_resolved: Callable[[ApprovalRequest, bool], None] | None = None

    def emit(self, name: str, *args: Any) -> None:
        handler = getattr(self, name, None)
        if handler is None:
            return
        try:
            handler(*args)
        except Exception as exc:  # pragma: no cover - UI bugs must not kill a turn
            log.warning("Assistant event handler %s raised: %s", name, exc)


@dataclass
class ToolCallRecord:
    """One tool call made during a turn, for the transcript and the tests."""

    name: str
    arguments: dict[str, Any]
    success: bool
    summary: str
    approval_id: str | None = None
    denied: bool = False


@dataclass
class AssistantReply:
    """What one user turn produced."""

    text: str
    tool_calls: list[ToolCallRecord] = field(default_factory=list)
    turns: int = 0
    cancelled: bool = False
    hit_turn_limit: bool = False

    @property
    def did_anything(self) -> bool:
        return bool(self.tool_calls)


class _PendingApproval:
    """A decision the loop is waiting for."""

    __slots__ = ("approved", "event", "request")

    def __init__(self, request: ApprovalRequest) -> None:
        self.request = request
        self.event = threading.Event()
        self.approved: bool | None = None


class Assistant:
    """A chat session: history, the tool loop and approval hand-offs."""

    def __init__(
        self,
        client: ClaudeClient,
        registry: ToolRegistry,
        permissions: PermissionEngine,
        *,
        system_prompt: Callable[[], str] | str,
        approvals_repo: Any = None,
        events: AssistantEvents | None = None,
        max_turns: int = 30,
        approval_timeout_seconds: float = 900.0,
    ) -> None:
        self._client = client
        self._registry = registry
        self._permissions = permissions
        self._system_prompt = system_prompt
        self._approvals = approvals_repo
        self.events = events or AssistantEvents()
        self.max_turns = max_turns
        self.approval_timeout = approval_timeout_seconds

        self.session_id = new_id("chat")
        self._history: list[dict[str, Any]] = []
        self._pending: dict[str, _PendingApproval] = {}
        self._lock = threading.RLock()
        self._busy = False

    # -- public -----------------------------------------------------------
    @property
    def history(self) -> list[dict[str, Any]]:
        return list(self._history)

    @property
    def is_busy(self) -> bool:
        return self._busy

    def reset(self) -> None:
        """Start a fresh conversation. Pending approvals are abandoned."""
        with self._lock:
            self._history.clear()
            for pending in self._pending.values():
                pending.approved = False
                pending.event.set()
            self._pending.clear()
            self.session_id = new_id("chat")

    def resolve_approval(self, approval_id: str, approved: bool) -> bool:
        """Called by the UI when the user clicks Approve or Deny.

        Records the decision with the permission engine (so the audit trail and
        the Approvals view agree) and wakes the waiting tool call.
        """
        self._permissions.resolve_approval(
            approval_id, approved, decided_by="user (chat)"
        )
        with self._lock:
            pending = self._pending.get(approval_id)
        if pending is None:
            return False
        pending.approved = approved
        pending.event.set()
        self.events.emit("on_approval_resolved", pending.request, approved)
        return True

    def pending_approvals(self) -> list[ApprovalRequest]:
        with self._lock:
            return [p.request for p in self._pending.values()]

    def ask(
        self,
        user_text: str,
        *,
        cancel_event: threading.Event | None = None,
    ) -> AssistantReply:
        """Run one user turn to completion and return the final answer."""
        user_text = user_text.strip()
        if not user_text:
            return AssistantReply(text="")

        with self._lock:
            if self._busy:
                return AssistantReply(
                    text="I am still working on the previous request. "
                         "Cancel it or wait for it to finish."
                )
            self._busy = True

        try:
            return self._run_turn(user_text, cancel_event)
        finally:
            self._busy = False

    # -- the loop ---------------------------------------------------------
    def _run_turn(
        self, user_text: str, cancel_event: threading.Event | None
    ) -> AssistantReply:
        messages = [*self._history, {"role": "user", "content": user_text}]
        reply = AssistantReply(text="")
        tools = self._registry.schemas()

        for turn in range(1, self.max_turns + 1):
            reply.turns = turn
            if cancel_event is not None and cancel_event.is_set():
                reply.cancelled = True
                reply.text = "Stopped before finishing."
                break

            self.events.emit("on_status", "Thinking…" if turn == 1 else "Deciding the next step…")
            try:
                response = self._client.send(
                    messages,
                    system=self._system_text(),
                    tools=tools or None,
                    cancel_event=cancel_event,
                )
            except TaskCancelledError:
                reply.cancelled = True
                reply.text = "Stopped."
                break

            assistant_content = self._serialise_content(response)
            messages.append({"role": "assistant", "content": assistant_content})

            if not response.tool_calls:
                reply.text = response.text.strip() or "(no reply)"
                break

            # Run every tool call the model asked for, in order, and hand the
            # results back as one user message of tool_result blocks.
            results: list[dict[str, Any]] = []
            for call in response.tool_calls:
                if cancel_event is not None and cancel_event.is_set():
                    results.append(self._tool_result_block(
                        call["id"], "The user stopped the task.", is_error=True
                    ))
                    reply.cancelled = True
                    continue
                block, record = self._run_tool(call, cancel_event)
                results.append(block)
                reply.tool_calls.append(record)

            messages.append({"role": "user", "content": results})

            if reply.cancelled:
                reply.text = "Stopped."
                break
        else:
            reply.hit_turn_limit = True
            reply.text = (
                f"I stopped after {self.max_turns} steps without finishing. "
                f"Here is where I got to; ask me to continue if you want."
            )

        # Only remember exchanges that ended normally; a cancelled turn is
        # kept too, so the user can say "continue".
        self._history = self._trim(messages)
        return reply

    def _run_tool(
        self, call: dict[str, Any], cancel_event: threading.Event | None
    ) -> tuple[dict[str, Any], ToolCallRecord]:
        name = call["name"]
        arguments = dict(call.get("arguments") or {})
        call_id = call["id"]

        self.events.emit("on_tool_started", name, redact_mapping(arguments))
        # No task_id: approvals and invocations reference the tasks table, and
        # a chat session is not a task. The session id travels in details.
        context = ToolContext(cancel_event=cancel_event)

        try:
            result = self._registry.execute(name, arguments, context=context)
        except ApprovalRequiredError as exc:
            block, record = self._handle_approval(
                name, arguments, call_id, exc, cancel_event
            )
            self.events.emit("on_tool_finished", name, record.success, record.summary)
            return block, record
        except SecurityError as exc:
            # Permission engine refusals and sandbox refusals (a path outside
            # the approved folders, a domain not on the allow-list) both land
            # here. The hint tells the model how the user can grant access.
            message = self._permission_hint(name, arguments, exc)
            self.events.emit("on_tool_finished", name, False, message)
            return (
                self._tool_result_block(call_id, message, is_error=True),
                ToolCallRecord(name, arguments, False, message),
            )
        except TaskCancelledError:
            raise
        except PlutoError as exc:
            message = getattr(exc, "user_message", None) or str(exc)
            self.events.emit("on_tool_finished", name, False, message)
            return (
                self._tool_result_block(call_id, f"Error: {message}", is_error=True),
                ToolCallRecord(name, arguments, False, message),
            )
        except Exception as exc:  # pragma: no cover - defensive
            message = f"{type(exc).__name__}: {exc}"
            log.exception("Tool %s crashed", name)
            self.events.emit("on_tool_finished", name, False, message)
            return (
                self._tool_result_block(call_id, f"Error: {message}", is_error=True),
                ToolCallRecord(name, arguments, False, message),
            )

        return self._finish_tool(name, arguments, call_id, result)

    def _finish_tool(
        self, name: str, arguments: dict[str, Any], call_id: str, result: ToolResult,
        approval_id: str | None = None,
    ) -> tuple[dict[str, Any], ToolCallRecord]:
        text = self._render_result(result)
        self.events.emit("on_tool_finished", name, result.success, result.summary or text[:120])
        return (
            self._tool_result_block(call_id, text, is_error=not result.success),
            ToolCallRecord(
                name, arguments, result.success,
                result.summary or (result.error or "")[:200],
                approval_id=approval_id,
            ),
        )

    # -- approvals --------------------------------------------------------
    def _handle_approval(
        self,
        name: str,
        arguments: dict[str, Any],
        call_id: str,
        exc: ApprovalRequiredError,
        cancel_event: threading.Event | None,
    ) -> tuple[dict[str, Any], ToolCallRecord]:
        tool = self._registry.get(name)
        request = self._permissions.request_approval(
            action_kind=tool.action_kind,
            risk_level=tool.risk_level,
            summary=_describe_call(name, arguments),
            tool_name=name,
            details={"arguments": redact_mapping(arguments), "chat_session": self.session_id},
        )
        pending = _PendingApproval(request)
        with self._lock:
            self._pending[request.id] = pending

        self.events.emit("on_approval_needed", request)
        self.events.emit("on_status", "Waiting for your approval…")

        approved = self._wait_for_decision(pending, cancel_event)

        with self._lock:
            self._pending.pop(request.id, None)

        if approved is None:
            message = (
                "No decision was made in time, so this action was not performed."
            )
            return (
                self._tool_result_block(call_id, message, is_error=True),
                ToolCallRecord(name, arguments, False, message, approval_id=request.id),
            )
        if not approved:
            message = "The user declined this action. Do not retry it; ask what they want instead."
            return (
                self._tool_result_block(call_id, message, is_error=True),
                ToolCallRecord(
                    name, arguments, False, "Declined by the user",
                    approval_id=request.id, denied=True,
                ),
            )

        context = ToolContext(approval_id=request.id, cancel_event=cancel_event)
        try:
            result = self._registry.execute(name, arguments, context=context)
        except PlutoError as err:
            message = getattr(err, "user_message", None) or str(err)
            return (
                self._tool_result_block(call_id, f"Error: {message}", is_error=True),
                ToolCallRecord(name, arguments, False, message, approval_id=request.id),
            )
        return self._finish_tool(name, arguments, call_id, result, approval_id=request.id)

    def _wait_for_decision(
        self, pending: _PendingApproval, cancel_event: threading.Event | None
    ) -> bool | None:
        """Block until the user decides, the approval is decided elsewhere
        (the Approvals view), the task is cancelled, or the wait times out."""
        deadline = time.monotonic() + self.approval_timeout
        while time.monotonic() < deadline:
            if pending.event.wait(timeout=0.5):
                return pending.approved
            if cancel_event is not None and cancel_event.is_set():
                return False
            # The user may have answered in the Approvals view instead.
            if self._approvals is not None:
                stored = self._approvals.get(pending.request.id)
                if stored is not None and not stored.is_pending:
                    return bool(stored.is_approved)
        return None

    # -- helpers ----------------------------------------------------------
    def _system_text(self) -> str:
        prompt = self._system_prompt
        return prompt() if callable(prompt) else prompt

    @staticmethod
    def _permission_hint(name: str, arguments: dict[str, Any], exc: Exception) -> str:
        reason = getattr(exc, "user_message", None) or str(exc)
        hint = ""
        lowered = reason.lower()
        if "folder" in lowered or "path" in lowered or "outside" in lowered:
            hint = (
                " If the user wants this folder used, call "
                "permissions.request_folder with the folder path; the user will "
                "be asked to allow it."
            )
        elif "domain" in lowered or "website" in lowered or "site" in lowered:
            hint = (
                " If the user wants this site used, call "
                "permissions.request_website with the domain; the user will be "
                "asked to allow it."
            )
        return f"Not permitted: {reason}.{hint}"

    @staticmethod
    def _render_result(result: ToolResult) -> str:
        payload: dict[str, Any] = {"success": result.success}
        if result.summary:
            payload["summary"] = result.summary
        if result.output is not None:
            payload["output"] = result.output
        if result.error:
            payload["error"] = result.error
        if not result.verified and result.success:
            payload["verified"] = False
            if result.verification_note:
                payload["verification_note"] = result.verification_note
        try:
            text = json.dumps(payload, default=str, ensure_ascii=False)
        except (TypeError, ValueError):
            text = str(payload)
        text = redact(text)
        if len(text) > MAX_TOOL_RESULT_CHARS:
            text = (
                text[:MAX_TOOL_RESULT_CHARS]
                + f"\n…[truncated: {len(text) - MAX_TOOL_RESULT_CHARS} more characters]"
            )
        return text

    @staticmethod
    def _tool_result_block(call_id: str, content: str, *, is_error: bool = False) -> dict[str, Any]:
        block: dict[str, Any] = {
            "type": "tool_result",
            "tool_use_id": call_id,
            "content": content,
        }
        if is_error:
            block["is_error"] = True
        return block

    @staticmethod
    def _serialise_content(response: Any) -> list[dict[str, Any]]:
        """Turn SDK content blocks into plain dicts the API accepts back."""
        blocks: list[dict[str, Any]] = []
        for raw in response.raw_content or []:
            kind = getattr(raw, "type", None)
            if kind == "text":
                text = getattr(raw, "text", "") or ""
                if text:
                    blocks.append({"type": "text", "text": text})
            elif kind == "tool_use":
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": raw.id,
                        "name": raw.name,
                        "input": dict(getattr(raw, "input", None) or {}),
                    }
                )
        if not blocks:
            # Fall back to the normalised fields so history never has an empty
            # assistant message, which the API rejects.
            if response.text:
                blocks.append({"type": "text", "text": response.text})
            for call in response.tool_calls:
                blocks.append(
                    {"type": "tool_use", "id": call["id"], "name": call["name"],
                     "input": dict(call.get("arguments") or {})}
                )
        return blocks or [{"type": "text", "text": "(empty)"}]

    @staticmethod
    def _trim(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Drop the oldest exchanges once the history grows too large.

        Always cuts at a user *text* message so a tool_use never loses its
        tool_result partner, which the API would reject.
        """
        def size(items: list[dict[str, Any]]) -> int:
            return sum(len(json.dumps(m, default=str)) for m in items)

        trimmed = list(messages)
        while len(trimmed) > 2 and size(trimmed) > MAX_HISTORY_CHARS:
            # Find the second plain user message and cut everything before it.
            cut = None
            seen = 0
            for index, message in enumerate(trimmed):
                if message["role"] == "user" and isinstance(message["content"], str):
                    seen += 1
                    if seen == 2:
                        cut = index
                        break
            if cut is None:
                break
            trimmed = trimmed[cut:]
        return trimmed


def _describe_call(name: str, arguments: dict[str, Any]) -> str:
    safe = redact_mapping(arguments)
    parts = []
    for key, value in safe.items():
        text = str(value)
        if len(text) > 80:
            text = text[:77] + "…"
        parts.append(f"{key}={text}")
    joined = ", ".join(parts)
    return f"{name}({joined})"[:1_900]
