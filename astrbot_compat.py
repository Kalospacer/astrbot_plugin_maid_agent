"""Centralized compatibility layer for AstrBot 4.27–4.29 and AstrBot 4.30+.

AstrBot 4.30 reorganizes internal agent runtime paths and storage layouts:
- ``astrbot.core.astr_agent_tool_exec`` -> ``astrbot.core.astr_agent_runtime.tool_executor``
- ``astrbot.core.tools.computer_tools`` -> ``astrbot.core.astr_agent_runtime.tools.computer_tools``
- ``astrbot.core.tools.message_tools`` -> ``astrbot.core.astr_agent_runtime.tools.message_tools``
- ``astrbot.core.astr_main_agent`` / ``astrbot.core.cron.events`` /
  ``astrbot.core.utils.history_saver`` -> ``context.agent.run_turn(...)``
- ``context.subagent_orchestrator`` -> ``context.agent._runtimes["astrbot"].agent_configs``
  (``AgentConfigStore`` / ``StoredAgentConfig``)
- ``FunctionToolManager.get_builtin_tool`` removed -> direct tool instantiation +
  ``get_registered_tools`` / ``filter_tools`` / ``resolve_tools``
- ``cfg["agent_runner"]`` -> ``cfg["agent"]``
- ``ToolLoopAgentRunner.reset`` gained explicit ``max_context_tokens`` parameter and
  ``step()`` yields typed ``TextDelta`` / ``ReasoningDelta`` / ``MessageCompleted`` events.
- ``AstrAgentContext`` gained ``permissions=AgentPermissions.from_event(event)``.

All version-sensitive imports and host runtime adaptations live here so business
modules stay clean, readable, and decoupled from AstrBot internal layout changes.
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any
from uuid import NAMESPACE_URL, uuid5
from weakref import WeakKeyDictionary

from astrbot.api import logger

_provider_config_locks: WeakKeyDictionary[Any, asyncio.Lock] = WeakKeyDictionary()

_DEFAULT_SUBAGENT_TOOL_NAMES = frozenset(
    {
        "spawn_agent",
        "list_agents",
        "wait_agent",
        "get_agent_result",
        "send_message",
        "cancel_agent",
    }
)


def _import_attr(candidates: tuple[tuple[str, str], ...], *, required: bool = True) -> Any:
    """Import the first available ``(module_path, attr_name)`` pair."""
    last_error: Exception | None = None
    for module_name, attr_name in candidates:
        try:
            module = importlib.import_module(module_name)
            return getattr(module, attr_name)
        except (ImportError, AttributeError) as exc:
            last_error = exc
            continue
    if required:
        tried = ", ".join(f"{mod}.{attr}" for mod, attr in candidates)
        raise ImportError(f"无法从 AstrBot 导入所需符号（已尝试: {tried}）") from last_error
    return None


def _import_module(candidates: tuple[str, ...], *, required: bool = True) -> Any:
    """Import the first available module from ``candidates``."""
    last_error: Exception | None = None
    for module_name in candidates:
        try:
            return importlib.import_module(module_name)
        except ImportError as exc:
            last_error = exc
            continue
    if required:
        raise ImportError(
            f"无法导入 AstrBot 模块（已尝试: {', '.join(candidates)}）"
        ) from last_error
    return None


# ---------------------------------------------------------------------------
# Core agent & tool types (dual-version exports)
# ---------------------------------------------------------------------------

FunctionTool = _import_attr(
    (
        ("astrbot.api.agents", "FunctionTool"),
        ("astrbot.core.agent.tool", "FunctionTool"),
    )
)
ToolSet = _import_attr(
    (
        ("astrbot.api.agents", "ToolSet"),
        ("astrbot.core.agent.tool", "ToolSet"),
    )
)
TextPart = _import_attr(
    (
        ("astrbot.api.agents", "TextPart"),
        ("astrbot.core.agent.message", "TextPart"),
    ),
    required=False,
)
AstrAgentContext = _import_attr(
    (
        ("astrbot.api.agents", "AstrAgentContext"),
        ("astrbot.core.astr_agent_context", "AstrAgentContext"),
    )
)
AgentContextWrapper = _import_attr(
    (
        ("astrbot.api.agents", "AgentContextWrapper"),
        ("astrbot.core.astr_agent_context", "AgentContextWrapper"),
    )
)
AgentPermissions = _import_attr(
    (
        ("astrbot.api.agents", "AgentPermissions"),
        ("astrbot.core.agent.runtime", "AgentPermissions"),
    ),
    required=False,
)
FunctionToolExecutor = _import_attr(
    (
        ("astrbot.core.astr_agent_runtime.tool_executor", "FunctionToolExecutor"),
        ("astrbot.core.astr_agent_tool_exec", "FunctionToolExecutor"),
    )
)
SUBAGENT_TOOL_NAMES: frozenset[str] = frozenset(
    _import_attr(
        (("astrbot.core.astr_agent_runtime.tools.subagent", "SUBAGENT_TOOL_NAMES"),),
        required=False,
    )
    or _DEFAULT_SUBAGENT_TOOL_NAMES
)

# Typed 4.30 runner events (None on <=4.29).
TextDelta = _import_attr(
    (
        ("astrbot.api.agents", "TextDelta"),
        ("astrbot.core.agent.events", "TextDelta"),
    ),
    required=False,
)
ReasoningDelta = _import_attr(
    (
        ("astrbot.api.agents", "ReasoningDelta"),
        ("astrbot.core.agent.events", "ReasoningDelta"),
    ),
    required=False,
)
MessageCompleted = _import_attr(
    (
        ("astrbot.api.agents", "MessageCompleted"),
        ("astrbot.core.agent.events", "MessageCompleted"),
    ),
    required=False,
)


def get_computer_tools_module() -> Any:
    """Return AstrBot's computer_tools module across 4.29 and 4.30+."""
    return _import_module(
        (
            "astrbot.core.astr_agent_runtime.tools.computer_tools",
            "astrbot.core.tools.computer_tools",
        ),
        required=False,
    )


def get_send_message_tool_class() -> Any:
    """Return ``SendMessageToUserTool`` across 4.29 and 4.30+."""
    return _import_attr(
        (
            ("astrbot.core.astr_agent_runtime.tools.message_tools", "SendMessageToUserTool"),
            ("astrbot.core.tools.message_tools", "SendMessageToUserTool"),
        ),
        required=False,
    )


def get_builtin_tool(tool_cls: Any, tool_mgr: Any = None) -> Any | None:
    """Resolve or instantiate an AstrBot builtin tool across 4.29 and 4.30+.

    - On AstrBot <=4.29 where ``tool_mgr.get_builtin_tool`` exists, use it so
      cached instances and disabled flags are respected; fall back to direct
      instantiation on ``KeyError`` (e.g. ``LocalExecuteShellTool`` in 4.29.4).
    - On AstrBot 4.30+ where ``get_builtin_tool`` was removed, instantiate
      ``tool_cls()`` directly.
    """
    if tool_cls is None:
        return None

    getter = getattr(tool_mgr, "get_builtin_tool", None) if tool_mgr is not None else None
    if callable(getter):
        try:
            tool = getter(tool_cls)
        except KeyError:
            # Builtin class not registered in 4.29 builtin map (e.g. LocalExecuteShellTool).
            pass
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "[大小姐模式] 获取内置工具失败: %s err=%s",
                getattr(tool_cls, "__name__", tool_cls),
                exc,
            )
            return None
        else:
            if tool is None:
                return None
            return tool if getattr(tool, "active", True) else None

    try:
        tool = tool_cls()
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "[大小姐模式] 实例化内置工具失败: %s err=%s",
            getattr(tool_cls, "__name__", tool_cls),
            exc,
        )
        return None
    return tool if getattr(tool, "active", True) else None


def get_send_message_tool(tool_mgr: Any = None) -> Any | None:
    """Return an active ``SendMessageToUserTool`` instance if available."""
    return get_builtin_tool(get_send_message_tool_class(), tool_mgr=tool_mgr)


# ---------------------------------------------------------------------------
# Agent context, runner reset, and streaming delta normalization
# ---------------------------------------------------------------------------


def _dataclass_or_callable_accepts_param(target: Any, name: str) -> bool:
    """Return True only when ``target`` explicitly declares parameter ``name``."""
    fields = getattr(target, "__dataclass_fields__", None)
    if isinstance(fields, dict) and name in fields:
        return True
    pydantic_fields = getattr(target, "__pydantic_fields__", None)
    if isinstance(pydantic_fields, dict) and name in pydantic_fields:
        return True
    try:
        sig = inspect.signature(target)
    except (TypeError, ValueError):
        return False
    param = sig.parameters.get(name)
    return param is not None and param.kind in (
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
        inspect.Parameter.KEYWORD_ONLY,
    )


def create_agent_context(context: Any, event: Any) -> Any:
    """Create ``AstrAgentContext`` with 4.30 ``AgentPermissions`` when supported."""
    if (
        AgentPermissions is not None
        and callable(getattr(AgentPermissions, "from_event", None))
        and _dataclass_or_callable_accepts_param(AstrAgentContext, "permissions")
    ):
        return AstrAgentContext(
            context=context,
            event=event,
            permissions=AgentPermissions.from_event(event),
        )
    return AstrAgentContext(context=context, event=event)


def runner_accepts_max_context_tokens(runner: Any) -> bool:
    """Whether ``runner.reset`` declares an explicit ``max_context_tokens`` parameter.

    Note: AstrBot 4.29 ``reset(..., **kwargs)`` accepts arbitrary kwargs but ignores
    ``max_context_tokens``, so we strictly check for an explicit named parameter.
    """
    reset_fn = getattr(runner, "reset", None)
    if not callable(reset_fn):
        return False
    return _dataclass_or_callable_accepts_param(reset_fn, "max_context_tokens")


async def reset_tool_loop_runner(
    runner: Any,
    *,
    provider: Any,
    request: Any,
    run_context: Any,
    tool_executor: Any,
    agent_hooks: Any,
    streaming: bool,
    llm_compress_instruction: str,
    llm_compress_keep_recent_ratio: float,
    llm_compress_provider: Any,
    truncate_turns: int,
    enforce_max_turns: int,
    tool_schema_mode: str,
    max_context_tokens: int,
) -> None:
    """Call ``runner.reset(...)`` cleanly on both AstrBot 4.29 and 4.30+."""
    common_kwargs = {
        "provider": provider,
        "request": request,
        "run_context": run_context,
        "tool_executor": tool_executor,
        "agent_hooks": agent_hooks,
        "streaming": streaming,
        "llm_compress_instruction": llm_compress_instruction,
        "llm_compress_keep_recent_ratio": llm_compress_keep_recent_ratio,
        "llm_compress_provider": llm_compress_provider,
        "truncate_turns": truncate_turns,
        "enforce_max_turns": enforce_max_turns,
        "tool_schema_mode": tool_schema_mode,
    }
    if runner_accepts_max_context_tokens(runner):
        await runner.reset(**common_kwargs, max_context_tokens=max_context_tokens)
        return

    try:
        provider_lock = _provider_config_locks.setdefault(provider, asyncio.Lock())
    except TypeError:
        provider_lock = asyncio.Lock()
    async with provider_lock:
        provider_cfg = getattr(provider, "provider_config", None)
        can_mutate = isinstance(provider_cfg, dict) and max_context_tokens > 0
        original = provider_cfg.get("max_context_tokens") if can_mutate else None
        if can_mutate:
            provider_cfg["max_context_tokens"] = max_context_tokens
        try:
            await runner.reset(**common_kwargs)
        finally:
            if can_mutate:
                if original is None:
                    provider_cfg.pop("max_context_tokens", None)
                else:
                    provider_cfg["max_context_tokens"] = original


def _chain_text(chain: Any) -> str:
    """Extract plain/think text from a 4.29 ``MessageChain``."""
    if chain is None:
        return ""
    segments = getattr(chain, "chain", None)
    if not segments:
        return ""
    parts: list[str] = []
    for seg in segments:
        text = getattr(seg, "text", None)
        if isinstance(text, str):
            parts.append(text)
            continue
        think = getattr(seg, "think", None)
        if isinstance(think, str):
            parts.append(think)
    return "".join(parts)


def is_step_response_event(resp: Any) -> bool:
    """Whether a ``runner.step()`` item signals a completed assistant message."""
    if MessageCompleted is not None and isinstance(resp, MessageCompleted):
        return True
    resp_type = getattr(resp, "type", "")
    return resp_type in ("llm_result", "message.completed")


def extract_stream_delta(resp: Any) -> tuple[str, str, Any] | None:
    """Normalize streaming deltas from 4.30 typed events and 4.29 ``streaming_delta``.

    Returns ``(channel, text, slot_key)`` where ``channel`` is ``"text"`` or
    ``"reasoning"``, or ``None`` if ``resp`` is not a non-empty delta event.
    """
    resp_type = getattr(resp, "type", "")
    is_v430_reasoning = (
        ReasoningDelta is not None and isinstance(resp, ReasoningDelta)
    ) or resp_type == "reasoning.delta"
    is_v430_text = (
        TextDelta is not None and isinstance(resp, TextDelta)
    ) or resp_type == "text.delta"
    if is_v430_reasoning or is_v430_text:
        text = getattr(resp, "text", "")
        if not isinstance(text, str) or not text:
            return None
        channel = "reasoning" if is_v430_reasoning else "text"
        slot_key = (
            str(getattr(resp, "message_id", "") or ""),
            int(getattr(resp, "part_index", 0) or 0),
        )
        return channel, text, slot_key

    if resp_type == "streaming_delta":
        data = getattr(resp, "data", None)
        chain = getattr(data, "chain", None)
        if chain is None:
            return None
        text = _chain_text(chain)
        if not text:
            return None
        channel = "reasoning" if getattr(chain, "type", None) == "reasoning" else "text"
        return channel, text, channel

    return None


# ---------------------------------------------------------------------------
# Configuration path compatibility (cfg["agent"] vs cfg["agent_runner"])
# ---------------------------------------------------------------------------


def get_agent_runner_config(config: Any) -> dict[str, Any]:
    """Read ``agent.config`` (AstrBot 4.30+) with fallback to ``agent_runner.config`` (<=4.29)."""
    if not isinstance(config, dict):
        return {}
    for key in ("agent", "agent_runner"):
        section = config.get(key)
        if isinstance(section, dict):
            inner = section.get("config")
            if isinstance(inner, dict) and inner:
                return inner
    for key in ("agent", "agent_runner"):
        section = config.get(key)
        if isinstance(section, dict):
            inner = section.get("config")
            if isinstance(inner, dict):
                return inner
    return {}


def resolve_session_plugins_name(context: Any, umo: str) -> list[str] | None:
    """Resolve ``event.plugins_name`` from session ``plugin_set`` safely."""
    if context is None or not callable(getattr(context, "get_config", None)):
        return None
    try:
        cfg = context.get_config(umo=umo)
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(cfg, dict):
        return None
    enabled_plugins = cfg.get("plugin_set", ["*"])
    if not isinstance(enabled_plugins, list) or "*" in enabled_plugins:
        return None
    return [str(name) for name in enabled_plugins]


# ---------------------------------------------------------------------------
# Worker configuration backend (4.30 AgentConfigStore vs 4.29 subagent_orchestrator)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class WorkerSpec:
    """Normalized worker (butler) definition across AstrBot 4.29 and 4.30+."""

    name: str
    provider_id: str | None = None
    system_prompt: str = ""
    tools: list[Any] | None = None
    begin_dialogs: list[Any] = field(default_factory=list)
    raw_handoff: Any = None


def _is_agent_config_store(obj: Any) -> bool:
    return (
        obj is not None
        and callable(getattr(obj, "list", None))
        and callable(getattr(obj, "save", None))
    )


def get_agent_config_store(context: Any) -> Any | None:
    """Return AstrBot 4.30's ``AgentConfigStore`` if available, else ``None``."""
    if _is_agent_config_store(context):
        return context
    agent_service = getattr(context, "agent", None)
    if agent_service is None:
        return None
    runtimes = getattr(agent_service, "_runtimes", None)
    if not isinstance(runtimes, dict):
        return None
    native_runtime = runtimes.get("astrbot")
    if native_runtime is None:
        return None
    store = getattr(native_runtime, "agent_configs", None)
    return store if _is_agent_config_store(store) else None


def _list_legacy_handoffs(context: Any) -> list[Any]:
    orchestrator = getattr(context, "subagent_orchestrator", None)
    handoffs = getattr(orchestrator, "handoffs", None) or []
    return [handoff for handoff in handoffs if getattr(handoff, "agent", None) is not None]


def _default_legacy_subagent_entry(name: str, default_persona: str) -> dict[str, Any]:
    return {
        "name": name,
        "enabled": True,
        "system_prompt": default_persona,
        "public_description": "把任务转交给管家执行",
        "provider_id": None,
        "tools": None,
    }


@asynccontextmanager
async def _optional_lock(lock: Any):
    if lock is not None and hasattr(lock, "__aenter__"):
        async with lock:
            yield
    else:
        yield


def _build_stored_agent_config(name: str, default_persona: str) -> Any:
    stored_cls = _import_attr(
        (
            ("astrbot.api.agents", "StoredAgentConfig"),
            ("astrbot.core.agent.config", "StoredAgentConfig"),
        )
    )
    return stored_cls(
        config_id=str(uuid5(NAMESPACE_URL, f"astrbot:agent-config:{name}")),
        name=name,
        description="把任务转交给管家执行",
        runtime="astrbot",
        config={"persona": {"system_prompt": default_persona, "tools": None}},
    )


async def list_worker_names(context: Any) -> list[str]:
    """List enabled worker names across AstrBot 4.30 ``AgentConfigStore`` and 4.29 handoffs."""
    store = get_agent_config_store(context)
    if store is not None:
        entries = await store.list()
        return sorted(
            {
                str(entry.name)
                for entry in entries
                if getattr(entry, "runtime", "") == "astrbot"
                and getattr(entry, "enabled", False)
                and str(getattr(entry, "name", "") or "").strip()
            }
        )

    names: set[str] = set()
    for handoff in _list_legacy_handoffs(context):
        name = str(getattr(getattr(handoff, "agent", None), "name", "") or "").strip()
        if name:
            names.add(name)
    return sorted(names)


async def ensure_default_worker(
    context_or_store: Any,
    config: Any,
    *,
    default_persona: str,
) -> bool:
    """Idempotently ensure a default worker exists when none are configured.

    - AstrBot 4.30+: checks ``AgentConfigStore.list()`` under ``store.lock`` and
      persists a ``StoredAgentConfig`` only if no ``runtime == "astrbot"`` record
      exists (never overwrites existing/disabled entries).
    - AstrBot <=4.29: checks ``subagent_orchestrator.agents`` in config and reloads
      ``context.subagent_orchestrator``.
    """
    try:
        name = str(getattr(config, "default_agent_name", "") or "butler").strip() or "butler"
        store = get_agent_config_store(context_or_store)
        if store is not None:
            async with _optional_lock(getattr(store, "lock", None)):
                existing = await store.list()
                if any(getattr(item, "runtime", "") == "astrbot" for item in existing):
                    return False
                await store.save(_build_stored_agent_config(name, default_persona))
            logger.warning("[大小姐模式] 未配置任何原生子代理，已自动创建默认管家: %s", name)
            return True

        orchestrator = getattr(context_or_store, "subagent_orchestrator", None)
        if orchestrator is None:
            return False
        cfg = context_or_store.get_config()
        orch_cfg = dict(cfg.get("subagent_orchestrator", {}) or {})
        if orch_cfg.get("agents"):
            return False
        orch_cfg["agents"] = [_default_legacy_subagent_entry(name, default_persona)]
        cfg["subagent_orchestrator"] = orch_cfg
        cfg.save_config()
        await orchestrator.reload_from_config(orch_cfg)
        logger.warning("[大小姐模式] 未配置任何 subagent，已自动创建默认 subagent: %s", name)
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("[大小姐模式] 自动创建默认 subagent 失败，派发将按白名单报错: %s", exc)
        return False


def _resolve_legacy_worker(
    context: Any,
    agent_name: str,
    *,
    fallback_agent_name: str | None = None,
) -> tuple[WorkerSpec, str]:
    handoffs = _list_legacy_handoffs(context)
    by_name: dict[str, Any] = {}
    for handoff in handoffs:
        raw_name = getattr(getattr(handoff, "agent", None), "name", None)
        if isinstance(raw_name, str) and raw_name.strip():
            by_name.setdefault(raw_name.strip().casefold(), handoff)

    target_key = agent_name.strip().casefold()
    selected = by_name.get(target_key)
    if selected is None and fallback_agent_name:
        fallback_key = fallback_agent_name.strip().casefold()
        if fallback_key != target_key and fallback_key in by_name:
            selected = by_name[fallback_key]
            fallback_resolved = (
                getattr(getattr(selected, "agent", None), "name", None) or fallback_agent_name
            )
            logger.warning(
                "[大小姐模式] 未找到名为 %s 的子 agent，已回退到默认子 agent: %s",
                agent_name,
                fallback_resolved,
            )

    if selected is None:
        raise ValueError(f"未找到可用的子 agent: {agent_name}")

    agent = selected.agent
    resolved_name = str(getattr(agent, "name", None) or agent_name)
    spec = WorkerSpec(
        name=resolved_name,
        provider_id=getattr(selected, "provider_id", None) or None,
        system_prompt=str(getattr(agent, "instructions", "") or ""),
        tools=getattr(agent, "tools", None),
        begin_dialogs=list(getattr(agent, "begin_dialogs", None) or []),
        raw_handoff=selected,
    )
    return spec, resolved_name


async def resolve_worker(
    context: Any,
    agent_name: str,
    *,
    fallback_agent_name: str | None = None,
    default_persona: str = "",
) -> tuple[WorkerSpec, str]:
    """Resolve a worker definition by name across AstrBot 4.30+ and <=4.29."""
    store = get_agent_config_store(context)
    if store is None:
        return _resolve_legacy_worker(
            context,
            agent_name,
            fallback_agent_name=fallback_agent_name,
        )

    entries = {
        entry.name.strip().casefold(): entry
        for entry in await store.list()
        if getattr(entry, "enabled", False) and getattr(entry, "runtime", "") == "astrbot"
    }
    target_key = agent_name.strip().casefold()
    selected = entries.get(target_key)
    if selected is None and fallback_agent_name:
        fallback_key = fallback_agent_name.strip().casefold()
        if fallback_key != target_key and fallback_key in entries:
            selected = entries[fallback_key]
            logger.warning(
                "[大小姐模式] 未找到管家 %s，已回退到默认管家: %s",
                agent_name,
                selected.name,
            )
    if selected is None:
        raise ValueError(f"未找到可用的子 agent: {agent_name}")

    entry_cfg = getattr(selected, "config", None) or {}
    persona = entry_cfg.get("persona") if isinstance(entry_cfg.get("persona"), dict) else {}
    model_cfg = entry_cfg.get("model") if isinstance(entry_cfg.get("model"), dict) else {}
    persona_id = str(persona.get("persona_id") or "").strip()

    profile = None
    if persona_id:
        persona_mgr = getattr(context, "persona_manager", None)
        getter = getattr(persona_mgr, "get_persona_v3_by_id", None)
        profile = getter(persona_id) if callable(getter) else None
        if profile is None:
            raise ValueError(f"管家的人格不存在: {persona_id}")

    # Fail-closed for migrated 4.29->4.30 records whose inline tools were dropped
    # by AstrBot's migrator and which have no linked persona yet.
    if profile is None and "tools" not in persona:
        raise ValueError(
            f"管家 {selected.name} 没有可验证的工具配置，请在 AstrBot 关联管家人格"
        )

    provider_id = str(model_cfg.get("provider_id") or "").strip() or None
    system_prompt = (
        (profile.get("prompt") if profile is not None else None)
        or persona.get("system_prompt")
        or default_persona
    )
    tools = profile.get("tools") if profile is not None else persona.get("tools")
    begin_dialogs = (
        list(profile.get("_begin_dialogs_processed") or [])
        if profile is not None
        else []
    )
    return (
        WorkerSpec(
            name=selected.name,
            provider_id=provider_id,
            system_prompt=str(system_prompt or ""),
            tools=tools,
            begin_dialogs=begin_dialogs,
        ),
        selected.name,
    )


# ---------------------------------------------------------------------------
# Tool enumeration, session plugin filtering, and selection resolution
# ---------------------------------------------------------------------------


def list_registered_tools(tool_mgr: Any) -> list[Any]:
    """Return registered plugin/MCP tools across 4.30 and 4.29 ``FunctionToolManager``."""
    if tool_mgr is None:
        return []
    getter = getattr(tool_mgr, "get_registered_tools", None)
    if callable(getter):
        return list(getter() or ())
    return list(getattr(tool_mgr, "func_list", None) or ())


def list_legacy_builtin_tools(tool_mgr: Any) -> list[Any]:
    """Return 4.29 builtin tools when exposed on ``FunctionToolManager``."""
    if tool_mgr is None:
        return []
    iter_builtin = getattr(tool_mgr, "iter_builtin_tools", None)
    if callable(iter_builtin):
        return list(iter_builtin() or ())
    builtin_map = getattr(tool_mgr, "builtin_func_list", None)
    if isinstance(builtin_map, dict):
        return list(builtin_map.values())
    return []


def filter_session_tools(event: Any, tools: Any) -> Any:
    """Filter plugin-owned tools by ``event.plugins_name`` when supported (4.30+)."""
    if event is None or tools is None:
        return tools
    filter_fn = _import_attr(
        (("astrbot.core.star.agent_capabilities", "filter_tools"),),
        required=False,
    )
    if callable(filter_fn):
        return filter_fn(event, tools)
    return tools


def resolve_selected_tools(
    selection: Any,
    candidates: list[Any],
    *,
    tool_mgr: Any = None,
    runtime_tools: dict[str, Any] | None = None,
) -> list[Any]:
    """Resolve a worker tool selection across 4.30 ``resolve_tools`` and 4.29 rules."""
    resolve_fn = _import_attr(
        (("astrbot.core.resource_settings", "resolve_tools"),),
        required=False,
    )
    if callable(resolve_fn):
        if isinstance(selection, list):
            direct_tools = [item for item in selection if isinstance(item, FunctionTool)]
            symbolic = [item for item in selection if not isinstance(item, FunctionTool)]
            resolved = resolve_fn(symbolic, candidates) if symbolic else []
            by_name = {t.name: t for t in resolved}
            for item in direct_tools:
                if getattr(item, "active", True):
                    by_name.setdefault(item.name, item)
            return list(by_name.values())
        return list(resolve_fn(selection, candidates))

    # AstrBot <=4.29 fallback resolution.
    if selection is None:
        return [tool for tool in candidates if getattr(tool, "active", True)]
    if not selection:
        return []

    by_name: dict[str, Any] = {}
    for tool in candidates:
        if getattr(tool, "active", True):
            by_name.setdefault(tool.name, tool)

    selected: dict[str, Any] = {}
    rt_map = runtime_tools or {}
    for item in selection:
        if isinstance(item, FunctionTool):
            if getattr(item, "active", True):
                selected[item.name] = item
            continue
        name = str(item).strip()
        if not name:
            continue
        found = by_name.get(name)
        if found is None and tool_mgr is not None:
            cand = tool_mgr.get_func(name)
            if cand is not None and getattr(cand, "active", True):
                found = cand
        if found is None:
            cand = rt_map.get(name)
            if cand is not None and getattr(cand, "active", True):
                found = cand
        if found is not None:
            selected[found.name] = found
    return list(selected.values())


# ---------------------------------------------------------------------------
# Main-session report relay (4.30 context.agent.run_turn vs 4.29 build_main_agent)
# ---------------------------------------------------------------------------


def has_agent_turn_service(context: Any) -> bool:
    """Whether AstrBot 4.30's programmatic ``context.agent.run_turn`` API is present."""
    agent_service = getattr(context, "agent", None)
    return callable(getattr(agent_service, "run_turn", None))


def get_maid_notification(event: Any) -> dict[str, Any] | None:
    """Read ``agent_metadata.maid_notification`` from an event if present."""
    getter = getattr(event, "get_extra", None)
    if not callable(getter):
        return None
    meta = getter("agent_metadata")
    if not isinstance(meta, dict):
        return None
    note = meta.get("maid_notification")
    return note if isinstance(note, dict) else None


def make_temp_text_part(text: str) -> Any:
    """Create a temporary ``TextPart`` for one-shot relay instructions."""
    if TextPart is None:
        return {"type": "text", "text": text}
    part = TextPart(text=text)
    marker = getattr(part, "mark_as_temp", None)
    return marker() if callable(marker) else part


def resolve_agent_turn_api() -> tuple[Any, Any, Any]:
    """Return ``(PlainInput, TurnStatus, chain_from_content)`` for 4.30 relay."""
    plain_input = _import_attr(
        (
            ("astrbot.api.agents", "PlainInput"),
            ("astrbot.core.agent.input", "PlainInput"),
        )
    )
    turn_status = _import_attr(
        (
            ("astrbot.api.agents", "TurnStatus"),
            ("astrbot.core.agent.runtime", "TurnStatus"),
            ("astrbot.core.agent.events", "TurnStatus"),
        )
    )
    chain_from_content = _import_attr(
        (
            ("astrbot.api.agents", "chain_from_content"),
            ("astrbot.core.agent_output_content", "chain_from_content"),
        )
    )
    return plain_input, turn_status, chain_from_content


def resolve_legacy_relay_api() -> dict[str, Any]:
    """Lazily resolve AstrBot <=4.29 main-agent relay dependencies."""
    return {
        "MainAgentBuildConfig": _import_attr(
            (
                ("astrbot.core.astr_main_agent", "MainAgentBuildConfig"),
                ("astrbot.core.astr_agent_runtime.main_agent", "MainAgentBuildConfig"),
            )
        ),
        "build_main_agent": _import_attr(
            (
                ("astrbot.core.astr_main_agent", "build_main_agent"),
                ("astrbot.core.astr_agent_runtime.main_agent", "build_main_agent"),
            )
        ),
        "CronMessageEvent": _import_attr((("astrbot.core.cron.events", "CronMessageEvent"),)),
        "persist_agent_history": _import_attr(
            (("astrbot.core.utils.history_saver", "persist_agent_history"),)
        ),
        "SendMessageToUserTool": get_send_message_tool_class(),
        "MessageSession": _import_attr(
            (("astrbot.core.platform.message_session", "MessageSession"),)
        ),
        "ProviderRequest": _import_attr(
            (
                ("astrbot.core.provider.entities", "ProviderRequest"),
                ("astrbot.api.provider", "ProviderRequest"),
            )
        ),
        "active_event_registry": _import_attr(
            (("astrbot.core.utils.active_event_registry", "active_event_registry"),)
        ),
        "session_lock_manager": _import_attr(
            (("astrbot.core.utils.session_lock", "session_lock_manager"),)
        ),
    }


__all__ = [
    "AgentContextWrapper",
    "AgentPermissions",
    "AstrAgentContext",
    "FunctionTool",
    "FunctionToolExecutor",
    "MessageCompleted",
    "ReasoningDelta",
    "SUBAGENT_TOOL_NAMES",
    "TextDelta",
    "TextPart",
    "ToolSet",
    "WorkerSpec",
    "create_agent_context",
    "ensure_default_worker",
    "extract_stream_delta",
    "filter_session_tools",
    "get_agent_config_store",
    "get_agent_runner_config",
    "get_builtin_tool",
    "get_computer_tools_module",
    "get_maid_notification",
    "get_send_message_tool",
    "get_send_message_tool_class",
    "has_agent_turn_service",
    "is_step_response_event",
    "list_legacy_builtin_tools",
    "list_registered_tools",
    "list_worker_names",
    "make_temp_text_part",
    "reset_tool_loop_runner",
    "resolve_agent_turn_api",
    "resolve_legacy_relay_api",
    "resolve_selected_tools",
    "resolve_session_plugins_name",
    "resolve_worker",
    "runner_accepts_max_context_tokens",
]
