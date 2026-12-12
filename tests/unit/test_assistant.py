"""Tests for the conversational assistant and the system tools.

The Claude API is replaced by a scripted fake that returns tool_use blocks
like the real SDK does, so the whole loop — tool call, permission check,
approval hand-off, result fed back, final answer — runs for real against real
tools on a real temporary filesystem.
"""

from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from pluto.agent.assistant import Assistant, AssistantEvents
from pluto.ai.client import ModelResponse
from pluto.core.constants import AutonomyMode
from pluto.core.models import ToolResult
from pluto.security.paths import PathGuard
from pluto.security.permissions import PermissionEngine
from pluto.tools.files import build_file_tools
from pluto.tools.registry import ToolRegistry
from pluto.tools.system import build_system_tools


# --------------------------------------------------------------------------
# A scripted Claude
# --------------------------------------------------------------------------
def _text_block(text: str) -> Any:
    return SimpleNamespace(type="text", text=text)


def _tool_block(call_id: str, name: str, **arguments: Any) -> Any:
    block = SimpleNamespace(type="tool_use", id=call_id, input=arguments)
    block.name = name
    return block


def _response(*blocks: Any) -> ModelResponse:
    text = "".join(b.text for b in blocks if b.type == "text")
    calls = [
        {"id": b.id, "name": b.name, "arguments": dict(b.input)}
        for b in blocks if b.type == "tool_use"
    ]
    return ModelResponse(
        text=text, tool_calls=calls, stop_reason="tool_use" if calls else "end_turn",
        model="fake", raw_content=list(blocks),
    )


class ScriptedClaude:
    """Returns the scripted responses in order and records what it was sent."""

    def __init__(self, script: list[ModelResponse]) -> None:
        self.script = list(script)
        self.sent: list[list[dict[str, Any]]] = []
        self.systems: list[str] = []
        self.tools_offered: list[Any] = []

    def send(self, messages, *, system=None, tools=None, max_tokens=None,
             temperature=None, cancel_event=None):
        self.sent.append([dict(m) for m in messages])
        self.systems.append(system or "")
        self.tools_offered.append(tools)
        if not self.script:
            return _response(_text_block("(script exhausted)"))
        return self.script.pop(0)


# --------------------------------------------------------------------------
# Fixtures
# --------------------------------------------------------------------------
@pytest.fixture()
def workspace(tmp_path: Path) -> Path:
    root = tmp_path / "home"
    (root / "Downloads").mkdir(parents=True)
    (root / "Documents").mkdir()
    (root / "Downloads" / "invoice_march.pdf").write_bytes(b"%PDF fake")
    (root / "Downloads" / "notes.txt").write_text("quarterly figures inside")
    (root / "Documents" / "plan.txt").write_text("secret plan")
    return root


@pytest.fixture()
def guard(workspace: Path) -> PathGuard:
    return PathGuard(allowed_roots=[workspace / "Downloads"])


@pytest.fixture()
def engine(approvals, audit) -> PermissionEngine:
    return PermissionEngine(
        autonomy_mode=AutonomyMode.ASSISTED, approval_repo=approvals, audit_repo=audit,
    )


@pytest.fixture()
def registry(engine, audit, invocations, guard, workspace, monkeypatch) -> ToolRegistry:
    monkeypatch.setattr("pluto.tools.system._home", lambda: workspace)
    domains: list[str] = []
    reg = ToolRegistry(engine, audit_repo=audit, invocation_repo=invocations)
    reg.register_all(build_file_tools(guard))
    reg.register_all(
        build_system_tools(
            guard,
            allowed_domains=lambda: list(domains),
            grant_folder=lambda path, read_only: str(guard.add_root(path, read_only=read_only)),
            grant_domain=domains.append,
            windows_available=False,
        )
    )
    reg.domains = domains  # type: ignore[attr-defined]
    yield reg
    reg.shutdown()


def make_assistant(script, registry, engine, approvals, **kwargs) -> tuple[Assistant, ScriptedClaude]:
    claude = ScriptedClaude(script)
    assistant = Assistant(
        claude,  # type: ignore[arg-type]
        registry,
        engine,
        system_prompt="You are Pluto.",
        approvals_repo=approvals,
        **kwargs,
    )
    return assistant, claude


# --------------------------------------------------------------------------
# The loop
# --------------------------------------------------------------------------
class TestToolLoop:
    def test_answers_from_tool_results_not_a_summary_line(
        self, registry, engine, approvals, workspace
    ):
        """The defining behaviour: search, get the result back, answer with it."""
        script = [
            _response(_tool_block("c1", "file.search",
                                  folder=str(workspace / "Downloads"), query="invoice")),
            _response(_text_block("Haan — invoice_march.pdf Downloads me hai.")),
        ]
        assistant, claude = make_assistant(script, registry, engine, approvals)

        reply = assistant.ask("mere computer me invoice hai?")

        assert reply.text == "Haan — invoice_march.pdf Downloads me hai."
        assert [c.name for c in reply.tool_calls] == ["file.search"]
        assert reply.tool_calls[0].success is True

        # The second request carried the tool result back to the model.
        second = claude.sent[1]
        assert second[-1]["role"] == "user"
        block = second[-1]["content"][0]
        assert block["type"] == "tool_result" and block["tool_use_id"] == "c1"
        assert "invoice_march.pdf" in block["content"]

    def test_tools_are_offered_to_the_model(self, registry, engine, approvals):
        assistant, claude = make_assistant([_response(_text_block("hi"))], registry, engine, approvals)
        assistant.ask("hello")
        names = {t["name"] for t in claude.tools_offered[0]}
        assert {"file.search", "system.info", "permissions.request_folder"} <= names

    def test_history_carries_across_turns(self, registry, engine, approvals):
        script = [_response(_text_block("one")), _response(_text_block("two"))]
        assistant, claude = make_assistant(script, registry, engine, approvals)
        assistant.ask("first")
        assistant.ask("second")
        roles = [m["role"] for m in claude.sent[1]]
        assert roles == ["user", "assistant", "user"]
        assert claude.sent[1][0]["content"] == "first"

    def test_reset_forgets_the_conversation(self, registry, engine, approvals):
        script = [_response(_text_block("one")), _response(_text_block("two"))]
        assistant, claude = make_assistant(script, registry, engine, approvals)
        assistant.ask("first")
        assistant.reset()
        assistant.ask("second")
        assert len(claude.sent[1]) == 1

    def test_turn_limit_is_enforced(self, registry, engine, approvals, workspace):
        folder = str(workspace / "Downloads")
        script = [
            _response(_tool_block(f"c{i}", "file.list", folder=folder)) for i in range(10)
        ]
        assistant, _ = make_assistant(script, registry, engine, approvals, max_turns=3)
        reply = assistant.ask("loop forever")
        assert reply.hit_turn_limit is True
        assert reply.turns == 3
        assert len(reply.tool_calls) == 3

    def test_tool_error_is_reported_back_not_raised(self, registry, engine, approvals, workspace):
        script = [
            _response(_tool_block("c1", "file.read", path=str(workspace / "Downloads" / "missing.txt"))),
            _response(_text_block("That file does not exist.")),
        ]
        assistant, claude = make_assistant(script, registry, engine, approvals)
        reply = assistant.ask("read missing.txt")
        assert reply.text == "That file does not exist."
        block = claude.sent[1][-1]["content"][0]
        assert block.get("is_error") is True

    def test_unknown_tool_is_reported_back(self, registry, engine, approvals):
        script = [
            _response(_tool_block("c1", "file.teleport", path="x")),
            _response(_text_block("I don't have that tool.")),
        ]
        assistant, claude = make_assistant(script, registry, engine, approvals)
        reply = assistant.ask("teleport")
        assert reply.tool_calls[0].success is False
        assert "unknown tool" in claude.sent[1][-1]["content"][0]["content"].lower()

    def test_cancel_stops_before_the_next_call(self, registry, engine, approvals, workspace):
        folder = str(workspace / "Downloads")
        script = [_response(_tool_block("c1", "file.list", folder=folder))] * 5
        assistant, _ = make_assistant(script, registry, engine, approvals)
        event = threading.Event()
        event.set()
        reply = assistant.ask("go", cancel_event=event)
        assert reply.cancelled is True
        assert reply.tool_calls == []

    def test_large_tool_output_is_truncated(self, registry, engine, approvals, workspace):
        big = workspace / "Downloads" / "big.txt"
        big.write_text("x" * 100_000)
        script = [
            _response(_tool_block("c1", "file.read", path=str(big), max_characters=100_000)),
            _response(_text_block("ok")),
        ]
        assistant, claude = make_assistant(script, registry, engine, approvals)
        assistant.ask("read big")
        content = claude.sent[1][-1]["content"][0]["content"]
        assert len(content) < 30_000
        assert "truncated" in content


# --------------------------------------------------------------------------
# Permissions and approvals
# --------------------------------------------------------------------------
class TestPermissionsInTheLoop:
    def test_path_outside_sandbox_comes_back_with_a_hint(
        self, registry, engine, approvals, workspace
    ):
        script = [
            _response(_tool_block("c1", "file.list", folder=str(workspace / "Documents"))),
            _response(_text_block("I need access to Documents.")),
        ]
        assistant, claude = make_assistant(script, registry, engine, approvals)
        assistant.ask("what's in Documents?")
        content = claude.sent[1][-1]["content"][0]["content"]
        assert "Not permitted" in content
        assert "permissions.request_folder" in content

    def test_request_folder_pauses_for_approval_then_grants(
        self, registry, engine, approvals, workspace, guard
    ):
        documents = workspace / "Documents"
        script = [
            _response(_tool_block("c1", "permissions.request_folder",
                                  path=str(documents), reason="to list it")),
            _response(_tool_block("c2", "file.list", folder=str(documents))),
            _response(_text_block("Documents has plan.txt.")),
        ]
        assistant, claude = make_assistant(script, registry, engine, approvals)

        shown: list[Any] = []
        assistant.events.on_approval_needed = shown.append

        def approve_when_asked() -> None:
            for _ in range(200):
                if shown:
                    assistant.resolve_approval(shown[0].id, True)
                    return
                threading.Event().wait(0.02)

        threading.Thread(target=approve_when_asked, daemon=True).start()
        reply = assistant.ask("what's in Documents?")

        assert reply.text == "Documents has plan.txt."
        assert shown and shown[0].action_kind == "change_permissions"
        assert guard.is_allowed(documents), "approval did not widen the sandbox"
        # The listing after approval saw the real file.
        listing = claude.sent[2][-1]["content"][0]["content"]
        assert "plan.txt" in listing
        # And the approval is on record as decided.
        stored = approvals.get(shown[0].id)
        assert stored is not None and stored.is_approved

    def test_denied_approval_does_not_grant_and_tells_the_model(
        self, registry, engine, approvals, workspace, guard
    ):
        documents = workspace / "Documents"
        script = [
            _response(_tool_block("c1", "permissions.request_folder",
                                  path=str(documents), reason="to list it")),
            _response(_text_block("Okay, I won't look there.")),
        ]
        assistant, claude = make_assistant(script, registry, engine, approvals)
        shown: list[Any] = []
        assistant.events.on_approval_needed = shown.append

        def deny_when_asked() -> None:
            for _ in range(200):
                if shown:
                    assistant.resolve_approval(shown[0].id, False)
                    return
                threading.Event().wait(0.02)

        threading.Thread(target=deny_when_asked, daemon=True).start()
        reply = assistant.ask("what's in Documents?")

        assert reply.tool_calls[0].denied is True
        assert not guard.is_allowed(documents)
        assert "declined" in claude.sent[1][-1]["content"][0]["content"].lower()
        assert reply.text == "Okay, I won't look there."

    def test_decision_made_in_the_approvals_view_is_honoured(
        self, registry, engine, approvals, workspace, guard
    ):
        """The user may answer in the Approvals view instead of the chat card."""
        documents = workspace / "Documents"
        script = [
            _response(_tool_block("c1", "permissions.request_folder",
                                  path=str(documents), reason="to list it")),
            _response(_text_block("done")),
        ]
        assistant, _ = make_assistant(script, registry, engine, approvals)
        shown: list[Any] = []
        assistant.events.on_approval_needed = shown.append

        def approve_elsewhere() -> None:
            for _ in range(200):
                if shown:
                    engine.resolve_approval(shown[0].id, True)
                    return
                threading.Event().wait(0.02)

        threading.Thread(target=approve_elsewhere, daemon=True).start()
        reply = assistant.ask("documents?")
        assert reply.tool_calls[0].success is True
        assert guard.is_allowed(documents)

    def test_approval_timeout_leaves_action_undone(
        self, registry, engine, approvals, workspace, guard
    ):
        documents = workspace / "Documents"
        script = [
            _response(_tool_block("c1", "permissions.request_folder",
                                  path=str(documents), reason="to list it")),
            _response(_text_block("no answer")),
        ]
        assistant, claude = make_assistant(
            script, registry, engine, approvals, approval_timeout_seconds=0.6
        )
        reply = assistant.ask("documents?")
        assert reply.tool_calls[0].success is False
        assert not guard.is_allowed(documents)
        assert "No decision" in claude.sent[1][-1]["content"][0]["content"]

    def test_request_website_grants_after_approval(self, registry, engine, approvals):
        script = [
            _response(_tool_block("c1", "permissions.request_website",
                                  domain="https://seller.flipkart.com/orders", reason="orders")),
            _response(_text_block("allowed")),
        ]
        assistant, _ = make_assistant(script, registry, engine, approvals)
        shown: list[Any] = []
        assistant.events.on_approval_needed = shown.append

        def approve() -> None:
            for _ in range(200):
                if shown:
                    assistant.resolve_approval(shown[0].id, True)
                    return
                threading.Event().wait(0.02)

        threading.Thread(target=approve, daemon=True).start()
        reply = assistant.ask("open flipkart seller")
        assert reply.tool_calls[0].success is True
        assert registry.domains == ["seller.flipkart.com"]  # type: ignore[attr-defined]

    def test_observe_mode_still_allows_reading(self, registry, engine, approvals, workspace):
        engine.set_autonomy_mode(AutonomyMode.OBSERVE)
        script = [
            _response(_tool_block("c1", "file.list", folder=str(workspace / "Downloads"))),
            _response(_text_block("two files")),
        ]
        assistant, _ = make_assistant(script, registry, engine, approvals)
        reply = assistant.ask("list downloads")
        assert reply.tool_calls[0].success is True

    def test_events_fire_in_order(self, registry, engine, approvals, workspace):
        script = [
            _response(_tool_block("c1", "file.list", folder=str(workspace / "Downloads"))),
            _response(_text_block("ok")),
        ]
        seen: list[str] = []
        events = AssistantEvents(
            on_status=lambda s: seen.append("status"),
            on_tool_started=lambda n, a: seen.append(f"start:{n}"),
            on_tool_finished=lambda n, ok, s: seen.append(f"end:{n}:{ok}"),
        )
        assistant, _ = make_assistant(script, registry, engine, approvals, events=events)
        assistant.ask("list")
        assert seen[0] == "status"
        assert "start:file.list" in seen
        assert "end:file.list:True" in seen
        assert seen.index("start:file.list") < seen.index("end:file.list:True")


# --------------------------------------------------------------------------
# System tools
# --------------------------------------------------------------------------
class TestSystemTools:
    def test_system_info_describes_the_machine(self, registry, workspace):
        result = registry.execute("system.info", {})
        assert result.success and result.verified
        assert result.output["drives"], "no drives reported"
        assert str(workspace / "Downloads") in result.output["allowed_folders"]
        assert result.output["windows_desktop_automation"] is False

    def test_user_folders_report_existence_and_permission(self, registry, workspace):
        result = registry.execute("system.user_folders", {})
        rows = {row["name"]: row for row in result.output["folders"]}
        assert rows["Downloads"]["exists"] is True
        assert rows["Downloads"]["allowed"] is True
        assert rows["Downloads"]["item_count"] == 2
        assert rows["Documents"]["exists"] is True
        assert rows["Documents"]["allowed"] is False
        assert rows["Pictures"]["exists"] is False

    def test_request_folder_is_always_confirm(self, registry):
        tool = registry.get("permissions.request_folder")
        from pluto.core.constants import ALWAYS_CONFIRM_ACTIONS
        assert tool.action_kind in ALWAYS_CONFIRM_ACTIONS

    def test_request_folder_refuses_missing_or_relative_paths(self, registry, engine, approvals, workspace):
        request = engine.request_approval(
            action_kind="change_permissions", risk_level=registry.get("permissions.request_folder").risk_level,
            summary="t",
        )
        engine.resolve_approval(request.id, True)
        from pluto.tools.registry import ToolContext

        ctx = ToolContext(approval_id=request.id)
        missing = registry.execute(
            "permissions.request_folder",
            {"path": str(workspace / "Nope"), "reason": "test"}, context=ctx,
        )
        assert missing.success is False

        request2 = engine.request_approval(
            action_kind="change_permissions", risk_level=registry.get("permissions.request_folder").risk_level,
            summary="t",
        )
        engine.resolve_approval(request2.id, True)
        relative = registry.execute(
            "permissions.request_folder",
            {"path": "Documents", "reason": "test"},
            context=ToolContext(approval_id=request2.id),
        )
        assert relative.success is False

    def test_request_website_rejects_junk(self, registry, engine, approvals):
        request = engine.request_approval(
            action_kind="change_permissions", risk_level=registry.get("permissions.request_website").risk_level,
            summary="t",
        )
        engine.resolve_approval(request.id, True)
        from pluto.tools.registry import ToolContext

        result = registry.execute(
            "permissions.request_website",
            {"domain": "not a domain", "reason": "test"},
            context=ToolContext(approval_id=request.id),
        )
        assert result.success is False
        assert registry.domains == []  # type: ignore[attr-defined]


class TestResultRendering:
    def test_secrets_are_redacted_before_reaching_the_model(self):
        # Assembled at runtime so the repository's own secret scanner does not
        # flag this file as containing a credential.
        fake_key = "sk-ant-" + "api03-" + "ABCDEFGHIJKLMNOPQRSTUVWX"
        rendered = Assistant._render_result(
            ToolResult.ok(output={"token": fake_key}, summary="s")
        )
        assert fake_key not in rendered

    def test_unverified_success_is_flagged(self):
        rendered = Assistant._render_result(
            ToolResult.ok(summary="wrote", verified=False, verification_note="no proof")
        )
        assert '"verified": false' in rendered
        assert "no proof" in rendered
