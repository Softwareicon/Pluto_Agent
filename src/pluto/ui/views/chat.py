"""Chat view — the main way in.

Talks to :class:`~pluto.agent.assistant.Assistant`: the user asks, Pluto uses
tools, the results come back to Pluto, and Pluto answers with what it found or
did. Approvals appear inline as Approve / Deny cards, so the user never has to
leave the conversation to let Pluto continue.

Everything slow runs off the GUI thread. The assistant's callbacks arrive on a
worker thread and are queued; a timer renders them on the GUI thread, so the
window and the Emergency Stop stay responsive throughout.
"""

from __future__ import annotations

import threading
from typing import Any

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from pluto.agent.assistant import AssistantReply
from pluto.core.application import PlutoApplication
from pluto.core.constants import AutonomyMode
from pluto.core.logging_config import get_logger
from pluto.core.models import ApprovalRequest
from pluto.ui.theme import Palette
from pluto.ui.widgets.common import (
    ApprovalCard,
    Card,
    PageHeader,
    run_in_background,
)

log = get_logger("ui.chat")

#: Friendly labels for the activity line, by tool name prefix.
_TOOL_VERBS: dict[str, str] = {
    "file.search": "Searching",
    "file.list": "Listing",
    "file.read": "Reading",
    "file.info": "Inspecting",
    "file.write": "Writing",
    "file.copy": "Copying",
    "file.move": "Moving",
    "file.create_folder": "Creating folder",
    "file.organize": "Organising",
    "sheet.": "Working on spreadsheet",
    "browser.navigate": "Opening",
    "browser.extract": "Reading page",
    "browser.click": "Clicking",
    "browser.fill": "Filling in",
    "browser.submit": "Submitting",
    "windows.": "Working on the desktop",
    "system.": "Checking this computer",
    "permissions.": "Asking for access",
}


def _activity_text(name: str, arguments: dict[str, Any]) -> str:
    verb = "Running"
    for prefix, label in _TOOL_VERBS.items():
        if name.startswith(prefix):
            verb = label
            break
    target = ""
    for key in ("query", "url", "path", "folder", "domain", "selector", "title"):
        value = arguments.get(key)
        if value:
            target = str(value)
            break
    if len(target) > 70:
        target = target[:67] + "…"
    return f"{verb} {target}".strip() + "…"


class MessageBubble(Card):
    """One message in the transcript."""

    def __init__(self, author: str, text: str, palette: Palette,
                 *, tone: str = "neutral", parent: QWidget | None = None) -> None:
        super().__init__(parent)

        colour = {
            "user": palette.primary,
            "pluto": palette.text,
            "error": palette.danger,
            "warning": palette.warning,
            "neutral": palette.text_muted,
            "activity": palette.text_muted,
        }.get(tone, palette.text_muted)

        header = QLabel(author)
        header.setStyleSheet(f"color: {colour}; font-weight: 600; font-size: 12px;")
        self.add(header)

        self.body_label = QLabel(text)
        self.body_label.setWordWrap(True)
        self.body_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        if tone == "activity":
            self.body_label.setStyleSheet(f"color: {palette.text_muted}; font-size: 12px;")
        self.add(self.body_label)

    def append_text(self, text: str) -> None:
        self.body_label.setText(self.body_label.text() + text)

    def set_text(self, text: str) -> None:
        self.body_label.setText(text)

    def text(self) -> str:
        return self.body_label.text()


class PromptBox(QPlainTextEdit):
    """Input that sends on Enter and newlines on Shift+Enter."""

    submitted = Signal()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                super().keyPressEvent(event)
            else:
                self.submitted.emit()
            return
        super().keyPressEvent(event)


class ChatView(QWidget):
    """Conversation with Pluto."""

    def __init__(self, app: PlutoApplication, palette: Palette,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.app = app
        self.palette_colours = palette
        self._busy = False
        self._cancel_event: threading.Event | None = None
        self._pending_events: list[tuple[str, tuple[Any, ...]]] = []
        self._pending_lock = threading.Lock()
        self._activity: MessageBubble | None = None
        self._activity_lines: list[str] = []
        self._approval_cards: dict[str, ApprovalCard] = {}

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)

        self.header = PageHeader(
            "Chat",
            "Ask in English, Hindi or Hinglish. Pluto looks, acts, asks before "
            "anything consequential, and answers with what it actually found.",
        )
        layout.addWidget(self.header)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QScrollArea.Shape.NoFrame)

        self.transcript_host = QWidget()
        self.transcript = QVBoxLayout(self.transcript_host)
        self.transcript.setContentsMargins(0, 0, 8, 0)
        self.transcript.setSpacing(10)
        self.transcript.addStretch(1)
        self.scroll.setWidget(self.transcript_host)
        layout.addWidget(self.scroll, stretch=1)

        layout.addLayout(self._build_composer())

        # Assistant callbacks arrive on a worker thread; render them here.
        self._wire_assistant_events()
        self._drain_timer = QTimer(self)
        self._drain_timer.timeout.connect(self._drain_events)
        self._drain_timer.start(150)

        self._greet()

    # -- construction -----------------------------------------------------
    def _build_composer(self) -> QVBoxLayout:
        wrapper = QVBoxLayout()
        wrapper.setSpacing(8)

        controls = QHBoxLayout()
        controls.addWidget(QLabel("Autonomy:"))

        self.mode_box = QComboBox()
        for mode in AutonomyMode:
            self.mode_box.addItem(mode.value.replace("_", " ").title(), mode)
        self.mode_box.setCurrentIndex(
            list(AutonomyMode).index(self.app.permissions.autonomy_mode)
        )
        self.mode_box.currentIndexChanged.connect(self._on_mode_changed)
        self.mode_box.setToolTip(
            "Observe: look only. Assisted: ask every time. Workflow: run "
            "approved workflows. Supervised: low-risk steps without asking. "
            "High-impact actions always ask."
        )
        controls.addWidget(self.mode_box)
        controls.addStretch(1)

        self.new_chat_button = QPushButton("New chat")
        self.new_chat_button.setToolTip("Forget this conversation and start again")
        self.new_chat_button.clicked.connect(self._new_chat)
        controls.addWidget(self.new_chat_button)

        self.cancel_button = QPushButton("Stop")
        self.cancel_button.setEnabled(False)
        self.cancel_button.clicked.connect(self._cancel_current)
        controls.addWidget(self.cancel_button)
        wrapper.addLayout(controls)

        composer = QHBoxLayout()
        self.prompt = PromptBox()
        self.prompt.setPlaceholderText(
            "What should Pluto do?  (Enter to send, Shift+Enter for a new line)"
        )
        self.prompt.setFixedHeight(84)
        self.prompt.submitted.connect(self._submit)
        composer.addWidget(self.prompt, stretch=1)

        self.send_button = QPushButton("Send")
        self.send_button.setObjectName("PrimaryButton")
        self.send_button.setFixedHeight(84)
        self.send_button.setFixedWidth(104)
        self.send_button.clicked.connect(self._submit)
        composer.addWidget(self.send_button)

        wrapper.addLayout(composer)
        return wrapper

    def _wire_assistant_events(self) -> None:
        events = self.app.assistant_events
        events.on_status = lambda text: self._queue("status", text)
        events.on_tool_started = lambda name, args: self._queue("tool_started", name, args)
        events.on_tool_finished = (
            lambda name, ok, summary: self._queue("tool_finished", name, ok, summary)
        )
        events.on_approval_needed = lambda request: self._queue("approval", request)
        events.on_approval_resolved = (
            lambda request, approved: self._queue("approval_resolved", request, approved)
        )

    # -- transcript -------------------------------------------------------
    def _add_message(self, author: str, text: str, tone: str = "neutral") -> MessageBubble:
        bubble = MessageBubble(author, text, self.palette_colours, tone=tone)
        self.transcript.insertWidget(self.transcript.count() - 1, bubble)
        QTimer.singleShot(40, self._scroll_to_bottom)
        return bubble

    def _add_widget(self, widget: QWidget) -> None:
        self.transcript.insertWidget(self.transcript.count() - 1, widget)
        QTimer.singleShot(40, self._scroll_to_bottom)

    def _scroll_to_bottom(self) -> None:
        bar = self.scroll.verticalScrollBar()
        bar.setValue(bar.maximum())

    def _greet(self) -> None:
        if not self.app.is_configured:
            self._add_message(
                "Pluto",
                "I need a Claude API key before I can do anything. Open Settings "
                "and add one — it is stored in Windows Credential Manager, not in "
                "a file.",
                tone="warning",
            )
            return

        folders = self.app.path_guard.allowed_roots
        if not folders:
            self._add_message(
                "Pluto",
                "Ready. No folders are allowed yet — when you ask me to look at "
                "your files, I will ask you to allow the folder right here in "
                "the chat. Try: \"what's in my Downloads?\"",
                tone="neutral",
            )
        else:
            self._add_message(
                "Pluto",
                f"Ready. I can work in {len(folders)} allowed folder(s), and I "
                f"will ask here if I need another. Tell me what you need.",
                tone="neutral",
            )

    def queue_system_message(self, text: str) -> None:
        """Thread-safe: queued here, rendered by the GUI timer."""
        self._queue("message", "Pluto", text, "neutral")

    # -- worker → GUI hand-off --------------------------------------------
    def _queue(self, kind: str, *args: Any) -> None:
        with self._pending_lock:
            self._pending_events.append((kind, args))

    def _drain_events(self) -> None:
        with self._pending_lock:
            events = self._pending_events
            self._pending_events = []
        for kind, args in events:
            try:
                self._render_event(kind, *args)
            except Exception as exc:  # pragma: no cover - never kill the timer
                log.warning("Chat event %s failed to render: %s", kind, exc)

    def _render_event(self, kind: str, *args: Any) -> None:
        if kind == "message":
            author, text, tone = args
            self._add_message(author, text, tone)
        elif kind == "status":
            self._set_activity_status(str(args[0]))
        elif kind == "tool_started":
            name, arguments = args
            self._append_activity("• " + _activity_text(name, arguments))
        elif kind == "tool_finished":
            name, ok, summary = args
            mark = "✓" if ok else "✗"
            text = str(summary or "")
            if len(text) > 110:
                text = text[:107] + "…"
            self._replace_last_activity(f"{mark} {text}" if text else mark)
        elif kind == "approval":
            self._show_approval(args[0])
        elif kind == "approval_resolved":
            request, approved = args
            card = self._approval_cards.get(request.id)
            if card is not None:
                card.set_resolved("Approved" if approved else "Denied")

    # -- activity line ----------------------------------------------------
    def _ensure_activity(self) -> MessageBubble:
        if self._activity is None:
            self._activity = self._add_message("Pluto is working", "", tone="activity")
            self._activity_lines = []
        return self._activity

    def _set_activity_status(self, status: str) -> None:
        bubble = self._ensure_activity()
        lines = [line for line in self._activity_lines if not line.startswith("⏳")]
        lines.append(f"⏳ {status}")
        self._activity_lines = lines
        bubble.set_text("\n".join(lines))

    def _append_activity(self, line: str) -> None:
        bubble = self._ensure_activity()
        self._activity_lines = [
            item for item in self._activity_lines if not item.startswith("⏳")
        ]
        self._activity_lines.append(line)
        bubble.set_text("\n".join(self._activity_lines))

    def _replace_last_activity(self, line: str) -> None:
        bubble = self._ensure_activity()
        lines = [item for item in self._activity_lines if not item.startswith("⏳")]
        if lines and lines[-1].startswith("• "):
            lines[-1] = lines[-1][2:].rstrip("…") + "  " + line
        else:
            lines.append(line)
        self._activity_lines = lines
        bubble.set_text("\n".join(lines))

    def _close_activity(self) -> None:
        if self._activity is not None:
            lines = [item for item in self._activity_lines if not item.startswith("⏳")]
            if lines:
                self._activity.set_text("\n".join(lines))
            else:
                self._activity.setParent(None)
                self._activity.deleteLater()
        self._activity = None
        self._activity_lines = []

    # -- approvals --------------------------------------------------------
    def _show_approval(self, request: ApprovalRequest) -> None:
        card = ApprovalCard(request, self.palette_colours)
        card.approved.connect(lambda rid: self._decide(rid, True))
        card.denied.connect(lambda rid: self._decide(rid, False))
        self._approval_cards[request.id] = card
        self._add_widget(card)

    def _decide(self, approval_id: str, approved: bool) -> None:
        card = self._approval_cards.get(approval_id)
        if card is not None:
            card.set_resolved("Approved" if approved else "Denied")
        self.app.assistant.resolve_approval(approval_id, approved)

    # -- sending ----------------------------------------------------------
    def _submit(self) -> None:
        request = self.prompt.toPlainText().strip()
        if not request or self._busy:
            return

        if not self.app.is_configured:
            self._add_message(
                "Pluto",
                "I still need a Claude API key. Open Settings to add one.",
                tone="warning",
            )
            return

        if self.app.emergency_stop.engaged:
            self._add_message(
                "Pluto",
                "Emergency Stop is engaged. Reset it before I can do anything.",
                tone="warning",
            )
            return

        self.prompt.clear()
        self._add_message("You", request, tone="user")
        self._set_busy(True)
        self._cancel_event = threading.Event()

        run_in_background(
            self._ask,
            request,
            self._cancel_event,
            on_success=self._on_finished,
            on_error=self._on_error,
        )

    def _ask(self, request: str, cancel_event: threading.Event) -> AssistantReply:
        """Runs on a worker thread. Touches no widgets."""
        return self.app.assistant.ask(request, cancel_event=cancel_event)

    # -- results ----------------------------------------------------------
    def _on_finished(self, reply: AssistantReply) -> None:
        self._drain_events()
        self._close_activity()
        self._set_busy(False)

        tone = "pluto"
        if reply.cancelled or reply.hit_turn_limit or (reply.tool_calls and all(not c.success for c in reply.tool_calls)):
            tone = "warning"

        self._add_message("Pluto", reply.text or "(no reply)", tone=tone)
        QTimer.singleShot(60, self._scroll_to_bottom)

    def _on_error(self, message: str, exc: Exception) -> None:
        self._drain_events()
        self._close_activity()
        self._set_busy(False)
        self._add_message("Pluto", message, tone="error")
        log.warning("Chat turn failed: %s", exc)

    # -- state ------------------------------------------------------------
    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        self.send_button.setEnabled(not busy)
        self.send_button.setText("Working…" if busy else "Send")
        self.prompt.setReadOnly(busy)
        self.cancel_button.setEnabled(busy)
        self.new_chat_button.setEnabled(not busy)

    def _cancel_current(self) -> None:
        if self._cancel_event is not None:
            self._cancel_event.set()
            self._add_message("Pluto", "Stopping…", tone="warning")

    def _new_chat(self) -> None:
        if self._busy:
            return
        self.app.assistant.reset()
        # Clear the transcript except the trailing stretch.
        while self.transcript.count() > 1:
            item = self.transcript.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()
        self._approval_cards.clear()
        self._activity = None
        self._activity_lines = []
        self._greet()

    def _on_mode_changed(self, index: int) -> None:
        # Qt returns str-subclass enums as plain strings, so an isinstance check
        # against AutonomyMode would silently never fire. Coerce instead.
        raw = self.mode_box.itemData(index)
        try:
            mode = AutonomyMode(raw)
        except (ValueError, TypeError):
            log.warning("Ignoring unrecognised autonomy mode from the combo: %r", raw)
            return

        self.app.set_autonomy_mode(mode)
        self._add_message(
            "Pluto",
            f"Autonomy mode is now {mode.value.replace('_', ' ')}. "
            + (
                "I will not change anything in this mode."
                if mode == AutonomyMode.OBSERVE
                else "High-impact actions still need your confirmation."
            ),
            tone="neutral",
        )

    def refresh(self) -> None:
        current = self.app.permissions.autonomy_mode
        index = list(AutonomyMode).index(current)
        if self.mode_box.currentIndex() != index:
            self.mode_box.blockSignals(True)
            self.mode_box.setCurrentIndex(index)
            self.mode_box.blockSignals(False)
