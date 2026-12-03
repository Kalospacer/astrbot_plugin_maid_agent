"""分开大小姐和管家的工具，并按管家配置提供独立记忆。"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

from astrbot.api import logger
from astrbot.api.star import StarTools
from astrbot.api.agents import FunctionTool, ToolSet
from astrbot.core.astr_agent_runtime.tools import computer_tools as ct
from astrbot.core.astr_agent_runtime.tools.subagent import SUBAGENT_TOOL_NAMES
from astrbot.core.config.agent_runner import resolve_context_compression_config
from astrbot.core.resource_settings import resolve_tools
from astrbot.core.star.agent_capabilities import filter_tools

if TYPE_CHECKING:
    from astrbot.api.event import AstrMessageEvent
    from astrbot.api.star import Context

from .config import _safe_int
from .constants import (
    MAID_AGENT_TOOL_NAME,
    MAID_DELIVER_FILE_TOOL_NAME,
    MAID_TOOL_NAMES,
    MAID_WORKER_ONLY_TOOL_NAMES,
    PLUGIN_DATA_DIR_NAME,
)

MEMORY_SUBDIR = "memory"
MEMORY_INDEX_FILENAME = "MEMORY.md"
MEMORY_MAX_LINES = 200
MEMORY_MAX_BYTES = 25_000

_RECURSION_TOOL_NAMES = frozenset(MAID_TOOL_NAMES) | SUBAGENT_TOOL_NAMES
_HANDOFF_TOOL_PREFIX = "transfer_to_"

_FILE_TOOL_CLASS_NAMES = ("FileReadTool", "FileWriteTool", "FileEditTool")

_SANDBOX_TOOL_CLASS_NAMES = (
    "ExecuteShellTool",
    "PythonTool",
    "FileUploadTool",
    "FileDownloadTool",
    "FileReadTool",
    "FileWriteTool",
    "FileEditTool",
    "GrepTool",
)
_LOCAL_TOOL_CLASS_NAMES = (
    "LocalExecuteShellTool",
    "ShellSessionTool",
    "LocalPythonTool",
    "FileReadTool",
    "FileWriteTool",
    "FileEditTool",
    "GrepTool",
)
_CUA_TOOL_CLASS_NAMES = (
    "CuaScreenshotTool",
    "CuaMouseClickTool",
    "CuaKeyboardTypeTool",
)


def _is_handoff_tool(tool: FunctionTool) -> bool:
    return tool.name in SUBAGENT_TOOL_NAMES or tool.name.startswith(_HANDOFF_TOOL_PREFIX)


def _is_recursion_tool(tool: FunctionTool) -> bool:
    return tool.name in _RECURSION_TOOL_NAMES


def _sanitize_child_toolset(tools: ToolSet | None) -> ToolSet | None:
    """Strip maid control-plane and handoff tools from a child's toolset.

    Returns None if the result is empty (caller treats None as "no tools").
    """
    if tools is None:
        return None
    sanitized = ToolSet()
    for tool in tools.tools:
        if not getattr(tool, "active", True):
            continue
        if _is_recursion_tool(tool) or _is_handoff_tool(tool):
            continue
        sanitized.add_tool(tool)
    return None if sanitized.empty() else sanitized


def apply_main_tool_policy(
    toolset: ToolSet | None,
    *,
    hide_native_tools: bool,
    hide_transfer_tools: bool,
    native_tool_whitelist: tuple[str, ...] | list[str] | set[str] = (),
) -> ToolSet | None:
    """Filter the main (mistress) model's toolset by maid-mode visibility policy.

    - ``hide_native_tools=True``: keep only the five ``maid_*`` tools (plus any
      tools explicitly listed in ``native_tool_whitelist``) so the main model
      delegates to the maid instead of calling AstrBot native tools.
    - Otherwise, when ``hide_transfer_tools=True``: drop all ``transfer_to_*``
      handoff tools while keeping the maid tools and the rest of the native tools.
    - Both flags off: keep everything else.

    The maid-only tools (``maid_report`` / ``maid_read``) are always removed.

    Guard: only applies when ``maid_agent`` is present in the toolset, so
    third-party agent runners that assemble their own tool lists are never
    stripped. Mutates ``toolset`` in place and returns it for convenience.
    """
    if toolset is None:
        return None
    if toolset.get_tool(MAID_AGENT_TOOL_NAME) is None:
        return toolset
    for name in MAID_WORKER_ONLY_TOOL_NAMES:
        toolset.remove_tool(name)
    if hide_native_tools:
        keep = set(MAID_TOOL_NAMES) | {
            str(name).strip() for name in (native_tool_whitelist or ()) if str(name).strip()
        }
        for tool in list(toolset.tools):
            if tool.name not in keep:
                toolset.remove_tool(tool.name)
    elif hide_transfer_tools:
        for tool in list(toolset.tools):
            if _is_handoff_tool(tool) or tool.name == MAID_DELIVER_FILE_TOOL_NAME:
                toolset.remove_tool(tool.name)
    return toolset


def _get_builtin_file_tools() -> dict[str, FunctionTool]:
    """Resolve the AstrBot builtin file tools (read/write/edit) by class.

    These are the same tools the main agent gets in local computer-use mode, so
    they already carry the platform's permission/audit machinery.
    """
    tools = [getattr(ct, name)() for name in _FILE_TOOL_CLASS_NAMES]
    return {tool.name: tool for tool in tools if tool.active}


def build_child_toolset(
    context: Context,
    *,
    selection: list[str] | None,
    event: AstrMessageEvent,
    umo: str,
    agent_name: str,
    memory_agent_names: list[str] | None,
) -> ToolSet | None:
    """从已启用的工具解析管家自己的选择，不继承大小姐过滤后的工具表。"""
    provider_settings = _load_provider_settings(context, umo)
    runtime = str(provider_settings.get("computer_use_runtime", "local"))
    tool_mgr = context.get_llm_tool_manager()
    runtime_tools = _get_runtime_computer_tools(runtime, provider_settings)
    plugin_tools = filter_tools(event, tool_mgr.get_full_tool_set())
    toolset = ToolSet(resolve_tools(selection, [*plugin_tools.tools, *runtime_tools.values()]))
    sanitized = _sanitize_child_toolset(toolset)
    for name in MAID_WORKER_ONLY_TOOL_NAMES:
        worker_tool = tool_mgr.get_func(name)
        if worker_tool is not None:
            sanitized = sanitized or ToolSet()
            sanitized.add_tool(worker_tool)
    if _agent_memory_enabled(memory_agent_names, agent_name):
        sanitized = _augment_with_file_tools(sanitized)
    return sanitized


def _augment_with_file_tools(
    toolset: ToolSet | None,
) -> ToolSet | None:
    file_tools = _get_builtin_file_tools()
    if not file_tools:
        return toolset
    result = toolset if toolset is not None else ToolSet()
    for tool in file_tools.values():
        result.add_tool(tool)
    return None if result.empty() else result


def _agent_memory_enabled(
    memory_agent_names: list[str] | None,
    agent_name: str,
) -> bool:
    if not memory_agent_names:
        return False
    target = agent_name.strip().casefold()
    return any(str(n).strip().casefold() == target for n in memory_agent_names)


def _load_provider_settings(context: Context, umo: str) -> dict[str, Any]:
    cfg = context.get_config(umo=umo)
    if not isinstance(cfg, dict):
        return {}
    settings = cfg.get("provider_settings", {})
    return settings if isinstance(settings, dict) else {}


def load_execution_settings(context: Context, umo: str) -> dict[str, Any]:
    """读取 AstrBot 4.30.2 的管家执行设置。"""
    config = context.get_config(umo=umo)
    if not isinstance(config, dict):
        config = {}
    provider_settings = config.get("provider_settings") or {}
    runner = (config.get("agent") or {}).get("config") or {}
    misc = runner.get("misc") or {}
    compression = runner.get("compression") or {}
    settings = resolve_context_compression_config(compression)
    settings["streaming_response"] = bool(provider_settings.get("streaming_response", False))
    settings["tool_call_timeout"] = _safe_int(
        misc.get("tool_call_timeout", provider_settings.get("tool_call_timeout", 60)), 60
    )
    settings["tool_schema_mode"] = str(
        misc.get("tool_schema_mode") or provider_settings.get("tool_schema_mode") or "full"
    )
    return settings


def _get_runtime_computer_tools(
    runtime: str, provider_settings: dict[str, Any]
) -> dict[str, FunctionTool]:
    """构造 AstrBot 4.30.2 对应运行环境的原生工具。"""
    if runtime == "sandbox":
        names = _SANDBOX_TOOL_CLASS_NAMES
        if provider_settings.get("sandbox", {}).get("booter") == "cua":
            names += _CUA_TOOL_CLASS_NAMES
    elif runtime == "local":
        names = _LOCAL_TOOL_CLASS_NAMES
    else:
        return {}
    tools = [getattr(ct, name)() for name in names]
    return {tool.name: tool for tool in tools if tool.active}


_UMO_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _sanitize_path_segment(value: str) -> str:
    cleaned = _UMO_SAFE_RE.sub("_", value).strip("._")
    return cleaned or "default"


def get_memory_dir(unified_msg_origin: str, agent_name: str) -> Path:
    """Return the per-(UMO, agent) memory directory.

    Isolated from the runtime transcript dir and not deleted by retention.
    """
    base = StarTools.get_data_dir(PLUGIN_DATA_DIR_NAME) / MEMORY_SUBDIR
    umo_digest = hashlib.sha256(unified_msg_origin.encode("utf-8")).hexdigest()[:12]
    umo_safe = f"{_sanitize_path_segment(unified_msg_origin)[:80]}-{umo_digest}"
    agent_safe = _sanitize_path_segment(agent_name)
    memory_dir = base / umo_safe / agent_safe
    memory_dir.mkdir(parents=True, exist_ok=True)
    return memory_dir


def get_memory_index_path(unified_msg_origin: str, agent_name: str) -> Path:
    return get_memory_dir(unified_msg_origin, agent_name) / MEMORY_INDEX_FILENAME


def load_memory_index_inline(unified_msg_origin: str, agent_name: str) -> str | None:
    """Load MEMORY.md inline, capped at 200 lines / 25000 bytes.

    Returns the inline text, or None if no memory file exists. If the file
    exceeds the cap, a split hint is appended instead of the overflow.
    """
    path = get_memory_index_path(unified_msg_origin, agent_name)
    if not path.exists():
        return None
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        logger.warning("[大小姐模式] 读取 MEMORY.md 失败: path=%s err=%s", path, exc)
        return None

    if len(raw.encode("utf-8")) <= MEMORY_MAX_BYTES:
        lines = raw.splitlines()
        if len(lines) <= MEMORY_MAX_LINES:
            return raw

    truncated_lines: list[str] = []
    total_bytes = 0
    for line in raw.splitlines():
        line_bytes = len((line + "\n").encode("utf-8"))
        if total_bytes + line_bytes > MEMORY_MAX_BYTES or len(truncated_lines) >= MEMORY_MAX_LINES:
            break
        truncated_lines.append(line)
        total_bytes += line_bytes
    truncated = "\n".join(truncated_lines)
    hint = (
        "\n\n[MEMORY.md 已超过内联上限（200 行 / 25000 bytes），仅显示前面部分。"
        "请将后续记忆拆分到独立的 topic 文件并在 MEMORY.md 中引用。]"
    )
    return truncated + hint
