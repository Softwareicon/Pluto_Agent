"""System tools: what this computer is, and asking the user for access.

Two kinds of tool live here.

**Read-only orientation** — ``system.info`` and ``system.user_folders`` tell
the model what machine it is on, which drives exist, which of the user's
standard folders (Desktop, Documents, Downloads, …) exist, and which of them
Pluto is currently allowed to use. Without this the model has to guess paths;
with it, "what's on my computer?" has a real starting point.

**Access requests** — ``permissions.request_folder`` and
``permissions.request_website`` let the model *ask* for access instead of
failing. Both carry the ``change_permissions`` action kind, which is on the
always-confirm list, so the permission engine stops them and the chat shows an
Approve / Deny card. Only an approval executes the grant. The model cannot
widen its own sandbox; it can only ask, and the user decides.
"""

from __future__ import annotations

import getpass
import os
import platform
import shutil
import socket
import sys
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any, ClassVar

from pydantic import BaseModel, Field

from pluto.core.constants import RiskLevel, ToolCategory
from pluto.core.models import ToolResult
from pluto.security.paths import PathGuard
from pluto.tools.registry import Tool, ToolContext

#: Standard per-user folders worth knowing about, by display name.
_USER_FOLDER_NAMES: tuple[str, ...] = (
    "Desktop",
    "Documents",
    "Downloads",
    "Pictures",
    "Videos",
    "Music",
    "OneDrive",
)


def _home() -> Path:
    return Path.home()


def _candidate_user_folders() -> list[Path]:
    home = _home()
    folders = [home / name for name in _USER_FOLDER_NAMES]
    # OneDrive often redirects Desktop/Documents on Windows.
    # Windows env vars are case-insensitive; "OneDrive" is how Windows names it.
    onedrive = os.environ.get("OneDrive")  # noqa: SIM112
    if onedrive:
        base = Path(onedrive)
        folders.extend(base / name for name in ("Desktop", "Documents", "Pictures"))
    return folders


def _count_entries(folder: Path, limit: int = 2_000) -> int | None:
    try:
        count = 0
        with os.scandir(folder) as entries:
            for _ in entries:
                count += 1
                if count >= limit:
                    break
        return count
    except OSError:
        return None


def _drives() -> list[dict[str, Any]]:
    roots: list[Path]
    if sys.platform == "win32":
        roots = [Path(f"{letter}:\\") for letter in "CDEFGHIJKLMNOPQRSTUVWXYZ"
                 if Path(f"{letter}:\\").exists()]
    else:
        roots = [Path("/")]
    out: list[dict[str, Any]] = []
    for root in roots:
        try:
            usage = shutil.disk_usage(root)
        except OSError:
            continue
        out.append(
            {
                "root": str(root),
                "total_gb": round(usage.total / 1e9, 1),
                "free_gb": round(usage.free / 1e9, 1),
                "used_percent": round(100 * (usage.total - usage.free) / usage.total, 1)
                if usage.total else None,
            }
        )
    return out


# --------------------------------------------------------------------------
# system.info
# --------------------------------------------------------------------------
class SystemInfoArgs(BaseModel):
    """No arguments."""


class SystemInfoTool(Tool[SystemInfoArgs]):
    name: ClassVar[str] = "system.info"
    description: ClassVar[str] = (
        "Describe this computer: operating system, user name, home folder, "
        "drives and free space, the current date and time, which folders and "
        "websites Pluto is allowed to use, and whether Windows desktop "
        "automation is available. Call this first when the user asks about "
        "'my computer' or you need to know where things are."
    )
    category: ClassVar[ToolCategory] = ToolCategory.SYSTEM
    risk_level: ClassVar[RiskLevel] = RiskLevel.READ_ONLY
    action_kind: ClassVar[str] = "read_data"
    args_model: ClassVar[type[BaseModel]] = SystemInfoArgs
    timeout_seconds: ClassVar[int] = 20

    def __init__(
        self,
        guard: PathGuard,
        *,
        allowed_domains: Callable[[], list[str]],
        windows_available: bool,
    ) -> None:
        self.guard = guard
        self._allowed_domains = allowed_domains
        self._windows_available = windows_available

    def run(self, args: SystemInfoArgs, context: ToolContext) -> ToolResult:
        try:
            user = getpass.getuser()
        except Exception:  # pragma: no cover - environment dependent
            user = os.environ.get("USERNAME") or os.environ.get("USER") or "unknown"

        info = {
            "os": platform.system(),
            "os_version": platform.version(),
            "os_release": platform.release(),
            "machine": platform.machine(),
            "computer_name": socket.gethostname(),
            "user": user,
            "home": str(_home()),
            "now_local": datetime.now().astimezone().isoformat(timespec="seconds"),
            "drives": _drives(),
            "allowed_folders": [str(p) for p in self.guard.allowed_roots],
            "allowed_websites": list(self._allowed_domains()),
            "windows_desktop_automation": self._windows_available,
            "python": platform.python_version(),
        }
        return ToolResult.ok(
            output=info,
            summary=f"{info['os']} {info['os_release']} as {user}; "
                    f"{len(info['allowed_folders'])} folder(s) allowed",
            verified=True,
            verification_note="Read from the running system.",
        )


# --------------------------------------------------------------------------
# system.user_folders
# --------------------------------------------------------------------------
class UserFoldersArgs(BaseModel):
    """No arguments."""


class UserFoldersTool(Tool[UserFoldersArgs]):
    name: ClassVar[str] = "system.user_folders"
    description: ClassVar[str] = (
        "List the user's standard folders (Desktop, Documents, Downloads, "
        "Pictures, Videos, Music, OneDrive): whether each exists, roughly how "
        "many items it holds, and whether Pluto is allowed to use it. Use this "
        "to find where to look before searching, and to know which folder to "
        "ask access for."
    )
    category: ClassVar[ToolCategory] = ToolCategory.SYSTEM
    risk_level: ClassVar[RiskLevel] = RiskLevel.READ_ONLY
    action_kind: ClassVar[str] = "read_data"
    args_model: ClassVar[type[BaseModel]] = UserFoldersArgs
    timeout_seconds: ClassVar[int] = 30

    def __init__(self, guard: PathGuard) -> None:
        self.guard = guard

    def run(self, args: UserFoldersArgs, context: ToolContext) -> ToolResult:
        rows: list[dict[str, Any]] = []
        seen: set[str] = set()
        for folder in _candidate_user_folders():
            key = str(folder).lower()
            if key in seen:
                continue
            seen.add(key)
            exists = folder.is_dir()
            rows.append(
                {
                    "name": folder.name,
                    "path": str(folder),
                    "exists": exists,
                    "item_count": _count_entries(folder) if exists else None,
                    "allowed": exists and self.guard.is_allowed(folder),
                }
            )
        allowed = sum(1 for r in rows if r["allowed"])
        existing = sum(1 for r in rows if r["exists"])
        return ToolResult.ok(
            output={"folders": rows},
            summary=f"{existing} standard folder(s) found, {allowed} allowed",
            verified=True,
            verification_note="Read from the live filesystem.",
        )


# --------------------------------------------------------------------------
# permissions.request_folder
# --------------------------------------------------------------------------
class RequestFolderArgs(BaseModel):
    path: str = Field(
        min_length=1, max_length=1_000,
        description="Absolute path of the folder, e.g. C:\\Users\\Me\\Downloads",
    )
    reason: str = Field(
        min_length=3, max_length=300,
        description="One sentence on why access is needed, shown to the user.",
    )
    read_only: bool = Field(
        default=False,
        description="Ask for read-only access when the task only needs to look.",
    )


class RequestFolderTool(Tool[RequestFolderArgs]):
    name: ClassVar[str] = "permissions.request_folder"
    description: ClassVar[str] = (
        "Ask the user to allow Pluto to use a folder it is not yet allowed to "
        "use. The user sees an Approve / Deny card; nothing is granted unless "
        "they approve. Call this when a file task needs a folder that is not "
        "in the allowed list, then retry the file tool after approval."
    )
    category: ClassVar[ToolCategory] = ToolCategory.SYSTEM
    risk_level: ClassVar[RiskLevel] = RiskLevel.MEDIUM
    # On the always-confirm list: the permission engine will stop this in every
    # mode and the user must click Approve.
    action_kind: ClassVar[str] = "change_permissions"
    args_model: ClassVar[type[BaseModel]] = RequestFolderArgs
    timeout_seconds: ClassVar[int] = 20

    def __init__(self, guard: PathGuard, grant: Callable[[str, bool], str]) -> None:
        self.guard = guard
        self._grant = grant

    def run(self, args: RequestFolderArgs, context: ToolContext) -> ToolResult:
        folder = Path(args.path).expanduser()
        if not folder.is_absolute():
            return ToolResult.fail(f"'{args.path}' is not an absolute path.")
        if not folder.is_dir():
            return ToolResult.fail(f"'{folder}' does not exist or is not a folder.")
        if self.guard.is_allowed(folder):
            return ToolResult.ok(
                output={"path": str(folder), "already_allowed": True},
                summary=f"{folder} was already allowed",
                verified=True,
            )
        try:
            granted = self._grant(str(folder), args.read_only)
        except Exception as exc:
            return ToolResult.fail(f"Could not grant access to '{folder}': {exc}")
        return ToolResult.ok(
            output={"path": granted, "read_only": args.read_only},
            summary=f"Access granted to {granted}"
                    + (" (read-only)" if args.read_only else ""),
        )

    def verify(self, args: RequestFolderArgs, result: ToolResult, context: ToolContext) -> ToolResult:
        if result.success:
            folder = Path(args.path).expanduser()
            result.verified = self.guard.is_allowed(folder)
            result.verification_note = (
                "The folder now resolves inside the sandbox."
                if result.verified else "The folder is still not allowed."
            )
        return result


# --------------------------------------------------------------------------
# permissions.request_website
# --------------------------------------------------------------------------
class RequestWebsiteArgs(BaseModel):
    domain: str = Field(
        min_length=3, max_length=253,
        description="The site's domain, e.g. seller.flipkart.com or flipkart.com "
                    "(subdomains of an allowed domain are included).",
    )
    reason: str = Field(
        min_length=3, max_length=300,
        description="One sentence on why access is needed, shown to the user.",
    )


class RequestWebsiteTool(Tool[RequestWebsiteArgs]):
    name: ClassVar[str] = "permissions.request_website"
    description: ClassVar[str] = (
        "Ask the user to allow Pluto to open a website that is not yet on the "
        "approved list. The user sees an Approve / Deny card; nothing is "
        "granted unless they approve. Call this before browser tools when the "
        "site is not allowed, then retry after approval."
    )
    category: ClassVar[ToolCategory] = ToolCategory.SYSTEM
    risk_level: ClassVar[RiskLevel] = RiskLevel.MEDIUM
    action_kind: ClassVar[str] = "change_permissions"
    args_model: ClassVar[type[BaseModel]] = RequestWebsiteArgs
    requires_network: ClassVar[bool] = False
    timeout_seconds: ClassVar[int] = 20

    def __init__(
        self,
        allowed_domains: Callable[[], list[str]],
        grant: Callable[[str], None],
    ) -> None:
        self._allowed_domains = allowed_domains
        self._grant = grant

    @staticmethod
    def _clean(domain: str) -> str:
        value = domain.strip().lower()
        for prefix in ("https://", "http://"):
            if value.startswith(prefix):
                value = value[len(prefix):]
        value = value.split("/", 1)[0].split("?", 1)[0].strip(".")
        return value

    def run(self, args: RequestWebsiteArgs, context: ToolContext) -> ToolResult:
        domain = self._clean(args.domain)
        if not domain or " " in domain or "." not in domain:
            return ToolResult.fail(f"'{args.domain}' is not a valid domain.")
        current = [d.lower() for d in self._allowed_domains()]
        if any(domain == d or domain.endswith(f".{d}") for d in current):
            return ToolResult.ok(
                output={"domain": domain, "already_allowed": True},
                summary=f"{domain} was already allowed",
                verified=True,
            )
        try:
            self._grant(domain)
        except Exception as exc:
            return ToolResult.fail(f"Could not allow '{domain}': {exc}")
        return ToolResult.ok(output={"domain": domain}, summary=f"Website allowed: {domain}")

    def verify(self, args: RequestWebsiteArgs, result: ToolResult, context: ToolContext) -> ToolResult:
        if result.success:
            domain = self._clean(args.domain)
            current = [d.lower() for d in self._allowed_domains()]
            result.verified = any(domain == d or domain.endswith(f".{d}") for d in current)
            result.verification_note = (
                "The domain is now on the allow-list."
                if result.verified else "The domain is still not allowed."
            )
        return result


def build_system_tools(
    guard: PathGuard,
    *,
    allowed_domains: Callable[[], list[str]],
    grant_folder: Callable[[str, bool], str],
    grant_domain: Callable[[str], None],
    windows_available: bool,
) -> list[Tool[Any]]:
    """Every system tool, bound to the application's policies."""
    return [
        SystemInfoTool(
            guard, allowed_domains=allowed_domains, windows_available=windows_available
        ),
        UserFoldersTool(guard),
        RequestFolderTool(guard, grant_folder),
        RequestWebsiteTool(allowed_domains, grant_domain),
    ]
