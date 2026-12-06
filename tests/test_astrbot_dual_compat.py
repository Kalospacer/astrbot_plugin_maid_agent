"""AstrBot 4.29.x 与 4.30.x 双版本兼容矩阵测试。"""

from __future__ import annotations

import ast
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from astrbot_plugin_maid_agent import astrbot_compat as compat
from astrbot_plugin_maid_agent.config import MAID_AGENT_PERSONA, MaidModeConfig
from astrbot_plugin_maid_agent.harness.api import ApiProxy
from astrbot_plugin_maid_agent.harness.db import Database
from astrbot_plugin_maid_agent.harness.drivers import DriverRegistry, SessionDriver
from astrbot_plugin_maid_agent.harness.events_shim import MaidAgentEvent, identity_from_event
from astrbot_plugin_maid_agent.harness.store import SessionStore
from astrbot_plugin_maid_agent.maid_dispatcher import _build_runner, ensure_default_subagent
from astrbot_plugin_maid_agent.main import MaidAgent
from astrbot_plugin_maid_agent.toolset_adapter import (
    _get_builtin_file_tools,
    _get_runtime_computer_tools,
    _sanitize_child_toolset,
    apply_main_tool_policy,
    build_child_toolset,
    load_execution_settings,
)

PLUGIN_ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# 1. Static import hygiene & real plugin import
# ---------------------------------------------------------------------------


def test_no_direct_removed_astrbot_imports_outside_compat():
    """6 处 4.30 移除/搬迁的模块导入必须全部集中在 astrbot_compat.py 内。"""
    forbidden_modules = {
        "astrbot.core.astr_agent_tool_exec",
        "astrbot.core.utils.history_saver",
        "astrbot.core.astr_main_agent",
        "astrbot.core.cron.events",
        "astrbot.core.tools.message_tools",
        "astrbot.core.tools.computer_tools",
        "astrbot.core.tools",
    }
    violations: list[str] = []
    for path in sorted(PLUGIN_ROOT.rglob("*.py")):
        if "webui" in path.parts or "tests" in path.parts or path.name == "astrbot_compat.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module in forbidden_modules:
                violations.append(f"{path.relative_to(PLUGIN_ROOT)}:{node.lineno} from {node.module}")
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name in forbidden_modules:
                        violations.append(f"{path.relative_to(PLUGIN_ROOT)}:{node.lineno} import {alias.name}")
    assert violations == []


def test_plugin_main_and_compat_symbols_load_cleanly():
    """真实导入插件主类与核心兼容符号，确保当前宿主版本零 ImportError。"""
    assert MaidAgent.__name__ == "MaidAgent"
    assert compat.FunctionToolExecutor is not None
    assert compat.get_computer_tools_module() is not None
    assert compat.get_send_message_tool_class() is not None
    assert {"spawn_agent", "list_agents", "wait_agent", "get_agent_result", "send_message", "cancel_agent"} <= compat.SUBAGENT_TOOL_NAMES


# ---------------------------------------------------------------------------
# 2. Execution settings dual matrix (agent vs agent_runner vs provider_settings)
# ---------------------------------------------------------------------------


def test_load_execution_settings_v430_agent_layout():
    cfg = {
        "agent": {
            "runtime": "astrbot",
            "config": {
                "compression": {
                    "max_turns": 20,
                    "trim_turns": 3,
                    "overflow_strategy": "llm_compress",
                    "instruction": "summarize concisely",
                    "keep_recent_ratio": 0.25,
                    "provider_id": "compress_llm",
                    "fallback_max_tokens": 64000,
                },
                "misc": {
                    "tool_call_timeout": 95,
                    "tool_schema_mode": "skills_like",
                },
            },
        },
        "provider_settings": {"streaming_response": True},
    }
    ctx = SimpleNamespace(get_config=lambda umo=None: cfg)
    settings = load_execution_settings(ctx, "umo:test")
    assert settings["max_context_length"] == 20
    assert settings["dequeue_context_length"] == 3
    assert settings["context_limit_reached_strategy"] == "llm_compress"
    assert settings["llm_compress_instruction"] == "summarize concisely"
    assert settings["llm_compress_keep_recent_ratio"] == 0.25
    assert settings["llm_compress_provider_id"] == "compress_llm"
    assert settings["fallback_max_context_tokens"] == 64000
    assert settings["tool_call_timeout"] == 95
    assert settings["tool_schema_mode"] == "skills_like"
    assert settings["streaming_response"] is True


def test_load_execution_settings_v429_agent_runner_layout():
    cfg = {
        "agent_runner": {
            "runner_type": "local",
            "config": {
                "compression": {
                    "max_turns": 12,
                    "trim_turns": 2,
                    "overflow_strategy": "truncate_by_turns",
                    "fallback_max_tokens": 32000,
                },
                "misc": {
                    "tool_call_timeout": 45,
                    "tool_schema_mode": "full",
                },
            },
        },
        "provider_settings": {"streaming_response": False},
    }
    ctx = SimpleNamespace(get_config=lambda umo=None: cfg)
    settings = load_execution_settings(ctx, "umo:test")
    assert settings["max_context_length"] == 12
    assert settings["dequeue_context_length"] == 2
    assert settings["fallback_max_context_tokens"] == 32000
    assert settings["tool_call_timeout"] == 45
    assert settings["tool_schema_mode"] == "full"
    assert settings["streaming_response"] is False


def test_load_execution_settings_v430_agent_takes_precedence_and_legacy_fallback():
    both_cfg = {
        "agent": {"config": {"misc": {"tool_call_timeout": 120}}},
        "agent_runner": {"config": {"misc": {"tool_call_timeout": 30}}},
        "provider_settings": {},
    }
    assert load_execution_settings(SimpleNamespace(get_config=lambda umo=None: both_cfg), "u")["tool_call_timeout"] == 120

    legacy_cfg = {
        "provider_settings": {
            "max_context_length": 8,
            "dequeue_context_length": 2,
            "tool_call_timeout": 77,
            "tool_schema_mode": "compact",
        }
    }
    legacy = load_execution_settings(SimpleNamespace(get_config=lambda umo=None: legacy_cfg), "u")
    assert legacy["max_context_length"] == 8
    assert legacy["dequeue_context_length"] == 2
    assert legacy["tool_call_timeout"] == 77
    assert legacy["tool_schema_mode"] == "compact"


# ---------------------------------------------------------------------------
# 3. Worker config & resolution dual matrix (4.30 AgentConfigStore vs 4.29 orchestrator)
# ---------------------------------------------------------------------------


class _FakeStoredConfig:
    def __init__(self, *, config_id: str, name: str, runtime: str = "astrbot", enabled: bool = True, config: dict | None = None, description: str = ""):
        self.config_id = config_id
        self.name = name
        self.runtime = runtime
        self.enabled = enabled
        self.config = config or {}
        self.description = description


class _FakeAgentConfigStore:
    def __init__(self, initial: list | None = None):
        self.lock = asyncio.Lock()
        self.items: list = list(initial or [])

    async def list(self):
        return list(self.items)

    async def save(self, record):
        self.items = [x for x in self.items if x.config_id != record.config_id]
        self.items.append(record)
        return record


def _v430_context(store, personas: dict | None = None):
    persona_map = personas or {}
    return SimpleNamespace(
        agent=SimpleNamespace(_runtimes={"astrbot": SimpleNamespace(agent_configs=store)}),
        persona_manager=SimpleNamespace(get_persona_v3_by_id=lambda pid: persona_map.get(pid)),
    )


@pytest.mark.asyncio
async def test_ensure_default_worker_v430_store_idempotent(monkeypatch):
    monkeypatch.setattr(
        compat,
        "_build_stored_agent_config",
        lambda name, persona: _FakeStoredConfig(
            config_id=f"id-{name}",
            name=name,
            runtime="astrbot",
            enabled=True,
            config={"persona": {"system_prompt": persona, "tools": None}},
        ),
    )
    store = _FakeAgentConfigStore()
    ctx = _v430_context(store)
    cfg = MaidModeConfig()

    assert await ensure_default_subagent(ctx, cfg) is True
    assert len(store.items) == 1
    assert store.items[0].name == cfg.default_agent_name
    assert store.items[0].config["persona"]["tools"] is None

    # Disabled existing entry must NOT be overwritten
    store.items[0].enabled = False
    store.items[0].name = "existing_butler"
    assert await ensure_default_subagent(ctx, cfg) is False
    assert await ensure_default_subagent(store, cfg) is False
    assert len(store.items) == 1
    assert store.items[0].name == "existing_butler"


@pytest.mark.asyncio
async def test_ensure_default_worker_v430_real_sqlite_store_when_available(tmp_path):
    """在真实 AstrBot 4.30 环境下验证真实 SQLite AgentConfigStore 读写。"""
    try:
        from astrbot.core.agent.config_store import AgentConfigStore
        from astrbot.core.db.sqlite import SQLiteDatabase
    except ImportError:
        pytest.skip("当前环境为 AstrBot <=4.29，无 AgentConfigStore")

    db = SQLiteDatabase(str(tmp_path / "astrbot.db"))
    await db.initialize()
    try:
        store = AgentConfigStore(db)
        cfg = MaidModeConfig()
        assert await ensure_default_subagent(store, cfg) is True
        (worker,) = await store.list()
        assert worker.name == cfg.default_agent_name
        assert worker.config["persona"]["tools"] is None

        edited = worker.model_copy(update={"enabled": False, "name": "现有管家"})
        await store.save(edited)
        assert await ensure_default_subagent(store, cfg) is False
        assert await store.list() == [edited]
    finally:
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_ensure_default_worker_v429_orchestrator_idempotent():
    saved_calls = []

    class _FakeCfg(dict):
        def save_config(self):
            saved_calls.append(dict(self))

    raw_cfg = _FakeCfg({"subagent_orchestrator": {"agents": []}})
    orchestrator = SimpleNamespace(
        handoffs=[],
        reload_from_config=AsyncMock(),
    )
    ctx = SimpleNamespace(
        subagent_orchestrator=orchestrator,
        get_config=lambda: raw_cfg,
    )
    cfg = MaidModeConfig(default_agent_name="butler")

    assert await ensure_default_subagent(ctx, cfg) is True
    assert len(raw_cfg["subagent_orchestrator"]["agents"]) == 1
    assert raw_cfg["subagent_orchestrator"]["agents"][0]["name"] == "butler"
    assert len(saved_calls) == 1
    orchestrator.reload_from_config.assert_awaited_once()

    # Second call is idempotent
    assert await ensure_default_subagent(ctx, cfg) is False
    assert len(saved_calls) == 1


@pytest.mark.asyncio
async def test_resolve_worker_v430_persona_fallback_and_migrated_guard():
    linked = _FakeStoredConfig(
        config_id="c1",
        name="Butler",
        config={
            "model": {"provider_id": "p-butler"},
            "persona": {"persona_id": "butler_p"},
        },
    )
    migrated = _FakeStoredConfig(
        config_id="c2",
        name="migrated_maid",
        config={
            "model": {"provider_id": "preserved"},
            "persona": {"persona_id": ""},
        },
    )
    missing_persona = _FakeStoredConfig(
        config_id="c3",
        name="broken_maid",
        config={"persona": {"persona_id": "ghost_persona"}},
    )
    store = _FakeAgentConfigStore([linked, migrated, missing_persona])
    ctx = _v430_context(
        store,
        personas={
            "butler_p": {
                "prompt": "你是资深管家",
                "tools": ["tool_a"],
                "_begin_dialogs_processed": [{"role": "user", "content": "hi"}],
            }
        },
    )

    spec, resolved_name = await compat.resolve_worker(ctx, "butler", default_persona=MAID_AGENT_PERSONA)
    assert resolved_name == "Butler"
    assert spec.provider_id == "p-butler"
    assert spec.system_prompt == "你是资深管家"
    assert spec.tools == ["tool_a"]
    assert spec.begin_dialogs == [{"role": "user", "content": "hi"}]

    # Fallback to default
    spec_fb, name_fb = await compat.resolve_worker(ctx, "unknown", fallback_agent_name="butler")
    assert name_fb == "Butler"
    assert spec_fb.provider_id == "p-butler"

    # Migrated record without persona or explicit tools must fail closed
    with pytest.raises(ValueError, match="没有可验证的工具配置"):
        await compat.resolve_worker(ctx, "migrated_maid")

    # Missing persona ID raises clear error
    with pytest.raises(ValueError, match="管家的人格不存在"):
        await compat.resolve_worker(ctx, "broken_maid")


@pytest.mark.asyncio
async def test_resolve_worker_v429_handoff_and_api_presets(tmp_path):
    handoff = SimpleNamespace(
        provider_id="p-429",
        agent=SimpleNamespace(
            name="butler",
            instructions="4.29 管家提示词",
            tools=["tool_x"],
            begin_dialogs=[{"role": "user", "content": "hello"}],
        ),
    )
    ctx_429 = SimpleNamespace(
        subagent_orchestrator=SimpleNamespace(handoffs=[handoff]),
        get_current_chat_provider_id=AsyncMock(return_value="p-default"),
        get_all_providers=lambda: [],
    )

    spec, resolved_name = await compat.resolve_worker(ctx_429, "BUTLER")
    assert resolved_name == "butler"
    assert spec.provider_id == "p-429"
    assert spec.system_prompt == "4.29 管家提示词"
    assert spec.tools == ["tool_x"]
    assert spec.raw_handoff is handoff
    assert await compat.list_worker_names(ctx_429) == ["butler"]

    # ApiProxy.preset_list & session_models work on both 4.29 and 4.30
    db = Database(tmp_path / "maid.sqlite")
    store = SessionStore(tmp_path, db)
    mux = SimpleNamespace(publish=Mock())
    host = SimpleNamespace(publish=Mock())
    try:
        registry_429 = DriverRegistry(ctx_429, store, mux, host, MaidModeConfig(allowed_agent_names=["butler"]))
        api_429 = ApiProxy(store=store, registry=registry_429, config_holder=SimpleNamespace())
        presets_429 = await api_429.preset_list({})
        assert [p["id"] for p in presets_429["presets"]] == ["butler"]

        cfg_store = _FakeAgentConfigStore([
            _FakeStoredConfig(
                config_id="c1",
                name="butler",
                config={"model": {"provider_id": "p-430"}, "persona": {"system_prompt": "ok", "tools": None}},
            ),
            _FakeStoredConfig(config_id="c2", name="other", enabled=False),
        ])
        ctx_430 = _v430_context(cfg_store)
        ctx_430.get_current_chat_provider_id = AsyncMock(return_value="p-default")
        ctx_430.get_all_providers = lambda: []
        registry_430 = DriverRegistry(ctx_430, store, mux, host, MaidModeConfig(allowed_agent_names=["butler", "other"]))
        api_430 = ApiProxy(store=store, registry=registry_430, config_holder=SimpleNamespace())
        presets_430 = await api_430.preset_list({})
        assert [p["id"] for p in presets_430["presets"]] == ["butler"]

        log = store.create_session(meta={"umo": "u:1", "agentName": "butler"})
        models = await api_430.session_models({"sessionId": log.session_id})
        assert models["current"]["provider"] == "p-430"
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 4. Builtin tools, runtime tools, isolation, and whitelist options
# ---------------------------------------------------------------------------


def test_get_builtin_tool_dual_mode():
    class _DummyTool:
        name = "dummy_tool"
        active = True

    class _InactiveTool:
        name = "inactive_tool"
        active = False

    # 4.30 mode: tool_mgr without get_builtin_tool instantiates directly
    mgr_430 = SimpleNamespace(func_list=[])
    inst = compat.get_builtin_tool(_DummyTool, tool_mgr=mgr_430)
    assert isinstance(inst, _DummyTool)
    assert compat.get_builtin_tool(_InactiveTool, tool_mgr=mgr_430) is None

    # 4.29 mode: tool_mgr with get_builtin_tool uses cached instance & handles KeyError fallback
    cached = _DummyTool()
    mgr_429 = SimpleNamespace(get_builtin_tool=lambda cls: cached)
    assert compat.get_builtin_tool(_DummyTool, tool_mgr=mgr_429) is cached

    def _raise_key_error(cls):
        raise KeyError("not registered")

    mgr_429_keyerr = SimpleNamespace(get_builtin_tool=_raise_key_error)
    assert isinstance(compat.get_builtin_tool(_DummyTool, tool_mgr=mgr_429_keyerr), _DummyTool)

    mgr_429_none = SimpleNamespace(get_builtin_tool=lambda cls: None)
    assert compat.get_builtin_tool(_DummyTool, tool_mgr=mgr_429_none) is None


def test_main_and_worker_keep_separate_tool_lists_including_430_subagent_tools():
    tools = [
        compat.FunctionTool(name=name, description="", parameters={})
        for name in ("maid_agent", "maid_report", "spawn_agent", "list_agents", "transfer_to_butler", "file_probe")
    ]
    main_set = apply_main_tool_policy(
        compat.ToolSet(list(tools)),
        hide_native_tools=True,
        hide_transfer_tools=True,
    )
    main_transfer_hidden = apply_main_tool_policy(
        compat.ToolSet(list(tools)),
        hide_native_tools=False,
        hide_transfer_tools=True,
    )
    worker_set = _sanitize_child_toolset(compat.ToolSet(list(tools)))

    assert {tool.name for tool in main_set.tools} == {"maid_agent"}
    assert {tool.name for tool in main_transfer_hidden.tools} == {"maid_agent", "file_probe"}
    assert {tool.name for tool in worker_set.tools} == {"maid_report", "file_probe"}


def test_build_child_toolset_proactive_send_tool_and_memory_file_tools():
    plugin_tool = compat.FunctionTool(name="custom_probe", description="", parameters={})
    report_tool = compat.FunctionTool(name="maid_report", description="", parameters={})
    read_tool = compat.FunctionTool(name="maid_read", description="", parameters={})

    class _MinimalToolMgr:
        """Simulates AstrBot 4.30 FunctionToolManager (no get_builtin_tool)."""

        def __init__(self, funcs):
            self.func_list = list(funcs)

        def get_full_tool_set(self):
            return compat.ToolSet(list(self.func_list))

        def get_func(self, name):
            return next((t for t in self.func_list if t.name == name), None)

        def get_registered_tools(self):
            return list(self.func_list)

    mgr = _MinimalToolMgr([plugin_tool, report_tool, read_tool])
    ctx = SimpleNamespace(
        get_llm_tool_manager=lambda: mgr,
        get_config=lambda umo=None: {"provider_settings": {"computer_use_runtime": "none"}},
    )
    proactive_event = SimpleNamespace(
        plugins_name=None,
        platform_meta=SimpleNamespace(support_proactive_message=True),
    )
    non_proactive_event = SimpleNamespace(
        plugins_name=None,
        platform_meta=SimpleNamespace(support_proactive_message=False),
    )

    # selection=None with proactive platform includes send_message_to_user
    ts_all = build_child_toolset(
        ctx, selection=None, event=proactive_event, umo="u:1", agent_name="butler", memory_agent_names=None
    )
    names_all = {t.name for t in ts_all.tools}
    assert {"custom_probe", "send_message_to_user", "maid_report", "maid_read"} <= names_all

    # selection=[] excludes send_message_to_user even on proactive platform (worker-only tools always stay)
    ts_empty = build_child_toolset(
        ctx, selection=[], event=proactive_event, umo="u:1", agent_name="butler", memory_agent_names=None
    )
    assert {t.name for t in ts_empty.tools} == {"maid_report", "maid_read"}

    # non-proactive platform excludes send_message_to_user
    ts_no_proactive = build_child_toolset(
        ctx, selection=None, event=non_proactive_event, umo="u:1", agent_name="butler", memory_agent_names=None
    )
    assert "send_message_to_user" not in {t.name for t in ts_no_proactive.tools}

    # memory-enabled worker gets builtin file tools without get_builtin_tool
    ts_mem = build_child_toolset(
        ctx, selection=[], event=non_proactive_event, umo="u:1", agent_name="butler", memory_agent_names=["butler"]
    )
    file_tools = _get_builtin_file_tools(ctx)
    assert len(file_tools) == 3
    assert set(file_tools.keys()) <= {t.name for t in ts_mem.tools}

    # local runtime computer tools resolve cleanly without get_builtin_tool
    local_tools = _get_runtime_computer_tools("local", mgr, {})
    assert "astrbot_file_read_tool" in local_tools


def test_whitelist_menu_keeps_saved_registered_and_native_tools():
    class _DualMgr:
        def __init__(self, tools, *, v430: bool):
            self.func_list = list(tools)
            if v430:
                self.get_registered_tools = lambda: list(self.func_list)
            else:
                self.iter_builtin_tools = lambda: [
                    compat.FunctionTool(name="legacy_builtin_tool", description="", parameters={})
                ]

    sample_tools = [
        compat.FunctionTool(name="plugin_example", description="", parameters={}),
        compat.FunctionTool(name="maid_agent", description="", parameters={}),
        compat.FunctionTool(name="maid_deliver_file", description="", parameters={}),
    ]

    for is_v430 in (True, False):
        plugin = object.__new__(MaidAgent)
        mgr = _DualMgr(sample_tools, v430=is_v430)
        plugin.context = SimpleNamespace(
            get_llm_tool_manager=lambda m=mgr: m,
            get_config=lambda: {"provider_settings": {"computer_use_runtime": "local"}},
        )
        plugin.maid_mode_config = MaidModeConfig(native_tool_whitelist=["already_saved"])
        plugin.config = SimpleNamespace(schema={"native_tool_whitelist": {}})
        req_tools = compat.ToolSet([compat.FunctionTool(name="req_extra_tool", description="", parameters={})])

        options = plugin._refresh_tool_whitelist_schema_options(req_tools)
        assert {"already_saved", "plugin_example", "req_extra_tool", "send_message_to_user", "astrbot_file_read_tool"} <= set(options)
        assert "maid_agent" not in options
        assert "maid_deliver_file" not in options
        if not is_v430:
            assert "legacy_builtin_tool" in options


# ---------------------------------------------------------------------------
# 5. Runner reset (4.30 kwarg vs 4.29 provider_config lock) & real follow_up
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reset_tool_loop_runner_v430_vs_v429_signature():
    # 4.30 runner: explicit max_context_tokens parameter -> no mutation of provider_config
    received_430: dict = {}

    class _Runner430:
        async def reset(self, *, provider, request, run_context, tool_executor, agent_hooks, streaming,
                        llm_compress_instruction, llm_compress_keep_recent_ratio, llm_compress_provider,
                        truncate_turns, enforce_max_turns, tool_schema_mode, max_context_tokens=None):
            received_430["max_context_tokens"] = max_context_tokens
            received_430["provider_cfg_during_reset"] = dict(provider.provider_config)

    class _FakeProvider:
        def __init__(self, cfg: dict):
            self.provider_config = cfg

    provider_430 = _FakeProvider({"id": "p430"})
    await compat.reset_tool_loop_runner(
        _Runner430(),
        provider=provider_430,
        request=None,
        run_context=None,
        tool_executor=None,
        agent_hooks=None,
        streaming=False,
        llm_compress_instruction="",
        llm_compress_keep_recent_ratio=0.15,
        llm_compress_provider=None,
        truncate_turns=1,
        enforce_max_turns=-1,
        tool_schema_mode="full",
        max_context_tokens=4096,
    )
    assert received_430["max_context_tokens"] == 4096
    assert "max_context_tokens" not in received_430["provider_cfg_during_reset"]
    assert "max_context_tokens" not in provider_430.provider_config

    # 4.29 runner: **kwargs only (no explicit max_context_tokens) -> scoped provider_config mutation + restore
    observed_429: dict = {}

    class _Runner429:
        async def reset(self, *, provider, request, run_context, tool_executor, agent_hooks, streaming,
                        llm_compress_instruction, llm_compress_keep_recent_ratio, llm_compress_provider,
                        truncate_turns, enforce_max_turns, tool_schema_mode, **kwargs):
            observed_429["kwargs"] = dict(kwargs)
            observed_429["during"] = provider.provider_config.get("max_context_tokens")

    provider_429 = _FakeProvider({"id": "p429", "max_context_tokens": 2048})
    await compat.reset_tool_loop_runner(
        _Runner429(),
        provider=provider_429,
        request=None,
        run_context=None,
        tool_executor=None,
        agent_hooks=None,
        streaming=False,
        llm_compress_instruction="",
        llm_compress_keep_recent_ratio=0.15,
        llm_compress_provider=None,
        truncate_turns=1,
        enforce_max_turns=-1,
        tool_schema_mode="full",
        max_context_tokens=8192,
    )
    assert observed_429["kwargs"] == {}
    assert observed_429["during"] == 8192
    assert provider_429.provider_config["max_context_tokens"] == 2048


@pytest.mark.asyncio
async def test_worker_consumes_running_follow_up_with_real_runner():
    """使用当前宿主真实 ToolLoopAgentRunner 验证 _build_runner + follow_up 双版本可用。"""
    from astrbot.core.platform.astr_message_event import AstrMessageEvent
    from astrbot.core.provider.entities import LLMResponse
    from astrbot.core.provider.provider import Provider
    from astrbot.core.star.context import Context

    entered = asyncio.Event()
    release_first = asyncio.Event()
    observed = []
    supports_mid_request_steer = compat.TextDelta is not None

    async def model_reply(**request):
        observed.append(request["contexts"])
        if len(observed) == 1:
            entered.set()
            if supports_mid_request_steer:
                await asyncio.Event().wait()
            else:
                await release_first.wait()
        return LLMResponse(role="assistant", completion_text="已收到补充")

    provider = MagicMock(spec=Provider)
    provider.provider_config = {"id": "test"}
    provider.get_model.return_value = "test"
    provider.text_chat = AsyncMock(side_effect=model_reply)
    event = MagicMock(spec=AstrMessageEvent)
    event.role = "member"
    event.get_extra = Mock(return_value=None)

    runner = await _build_runner(
        context=MagicMock(spec=Context),
        event=event,
        provider=provider,
        prompt="整理目录",
        image_urls=[],
        system_prompt="只处理用户指定的内容。",
        tools=None,
        contexts=[],
        stream=False,
        tool_call_timeout=10,
        llm_compress_instruction="",
        llm_compress_keep_recent_ratio=0.15,
        llm_compress_provider=None,
        truncate_turns=1,
        enforce_max_turns=-1,
        tool_schema_mode="full",
        max_context_tokens=1024,
        session_id="isolated-maid",
    )

    step_events = []

    async def step():
        async for ev in runner.step():
            step_events.append(ev)

    task = asyncio.create_task(step())
    try:
        await asyncio.wait_for(entered.wait(), 3)
        ticket = runner.follow_up(message_text="照片别动")
        assert ticket is not None and not ticket.consumed
        if not supports_mid_request_steer:
            release_first.set()
        await asyncio.wait_for(task, 3)
        assert any(compat.is_step_response_event(ev) for ev in step_events)
        assert runner.get_final_llm_resp().completion_text == "已收到补充"
        if supports_mid_request_steer:
            assert ticket.consumed
            assert len(observed) == 2 and "照片别动" in repr(observed[-1])
        else:
            assert ticket.resolved.is_set()
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


# ---------------------------------------------------------------------------
# 6. Streaming response normalization (4.29 streaming_delta vs 4.30 typed events)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stream_delta_and_completion_dual_format(tmp_path):
    db = Database(tmp_path / "maid.sqlite")
    store = SessionStore(tmp_path, db)
    mux = SimpleNamespace(publish=Mock())
    host = SimpleNamespace(publish=Mock())
    try:
        registry = DriverRegistry(SimpleNamespace(), store, mux, host, MaidModeConfig())
        log = store.create_session(meta={"umo": "u:1"})
        driver = SessionDriver(registry, log.session_id)

        # 4.29 events
        legacy_text = SimpleNamespace(
            type="streaming_delta",
            data=SimpleNamespace(chain=SimpleNamespace(type=None, chain=[SimpleNamespace(text="hello ")])),
        )
        legacy_think = SimpleNamespace(
            type="streaming_delta",
            data=SimpleNamespace(chain=SimpleNamespace(type="reasoning", chain=[SimpleNamespace(think="thinking...")])),
        )
        legacy_done = SimpleNamespace(type="llm_result")
        assert compat.is_step_response_event(legacy_done) is True
        assert compat.is_step_response_event(legacy_text) is False

        idx_429: dict = {}
        await driver._consume_response(legacy_think, 1, 1, idx_429)
        await driver._consume_response(legacy_text, 1, 1, idx_429)
        assert idx_429 == {"reasoning": 0, "text": 1}

        # 4.30 typed events (real classes on 4.30+, duck-typed fallback on <=4.29)
        if compat.ReasoningDelta is not None and compat.TextDelta is not None and compat.MessageCompleted is not None:
            v430_reason = compat.ReasoningDelta(message_id="m1", part_index=0, text="step1")
            v430_text = compat.TextDelta(message_id="m1", part_index=1, text="answer")
            v430_done = compat.MessageCompleted(message_id="m1", content=())
        else:
            v430_reason = SimpleNamespace(type="reasoning.delta", message_id="m1", part_index=0, text="step1")
            v430_text = SimpleNamespace(type="text.delta", message_id="m1", part_index=1, text="answer")
            v430_done = SimpleNamespace(type="message.completed", message_id="m1", content=())
        assert compat.is_step_response_event(v430_done) is True

        idx_430: dict = {}
        await driver._consume_response(v430_reason, 1, 2, idx_430)
        await driver._consume_response(v430_text, 1, 2, idx_430)
        assert idx_430 == {("m1", 0): 0, ("m1", 1): 1}

        chunks = [e["data"]["chunk"] for e in log.read_events() if e["type"] == "assistant/chunk"]
        assert chunks == [
            {"type": "reasoning-delta", "index": 0, "text": "thinking..."},
            {"type": "text-delta", "index": 1, "text": "hello "},
            {"type": "reasoning-delta", "index": 0, "text": "step1"},
            {"type": "text-delta", "index": 1, "text": "answer"},
        ]
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 7. MaidAgentEvent plugin_set & API-key admin role snapshot
# ---------------------------------------------------------------------------


def test_maid_agent_event_plugins_name_and_admin_extra():
    src_event = SimpleNamespace(
        get_sender_id=lambda: "u1",
        get_sender_name=lambda: "Alice",
        get_self_id=lambda: "bot1",
        get_group_id=lambda: "",
        platform_meta=SimpleNamespace(
            name="aiocqhttp", description="", id="qq",
            support_streaming_message=False, support_proactive_message=True,
        ),
        message_obj=SimpleNamespace(message_str="hi"),
        role="admin",
        get_extra=lambda k, d=None: False if k == "_api_key_allow_admin_role" else d,
    )
    snap = identity_from_event(src_event)
    assert snap["canUseAdminRole"] is False

    ctx_restricted = SimpleNamespace(get_config=lambda umo=None: {"plugin_set": ["astrbot_plugin_maid_agent", "foo"]})
    ev1 = MaidAgentEvent(context=ctx_restricted, unified_msg_origin="qq:FriendMessage:u1", identity=snap)
    assert ev1.plugins_name == ["astrbot_plugin_maid_agent", "foo"]
    assert ev1.get_extra("_api_key_allow_admin_role") is False

    ctx_all = SimpleNamespace(get_config=lambda umo=None: {"plugin_set": ["*"]})
    ev2 = MaidAgentEvent(context=ctx_all, unified_msg_origin="qq:FriendMessage:u1", identity=snap)
    assert ev2.plugins_name is None


# ---------------------------------------------------------------------------
# 8. Main-session report relay dual matrix (4.30 run_turn vs 4.29 legacy)
# ---------------------------------------------------------------------------


def _make_relay_plugin(tmp_path, context, *, active_epochs: set[int] | None = None):
    db = Database(tmp_path / "maid.sqlite")
    plugin = object.__new__(MaidAgent)
    plugin.db = db
    plugin.context = context
    plugin.maid_mode_config = MaidModeConfig()
    epochs = active_epochs if active_epochs is not None else {1}
    plugin.registry = SimpleNamespace(epoch_active=lambda umo, ep: ep in epochs)
    return plugin, db


@pytest.mark.asyncio
async def test_relay_v430_tool_dedup_failure_retry_and_mid_delivery_guard(tmp_path, monkeypatch):
    class _Status:
        COMPLETED = "completed"
        FAILED = "failed"
        CANCELLED = "cancelled"

    monkeypatch.setattr(
        "astrbot_plugin_maid_agent.main.resolve_agent_turn_api",
        lambda: (lambda text: {"plain": text}, _Status, lambda content: f"CHAIN:{content}"),
    )

    task = {"taskId": "t1", "umo": "qq:FriendMessage:1", "conversationId": "cid-1", "epoch": 1, "description": "查资料"}
    report = {"state": "ready", "summary": "已查完"}

    # (a) Tool output takes precedence over reply output; unrelated UMO filtered out
    sent: list = []

    class _FakeRunSuccess:
        async def events(self):
            yield SimpleNamespace(type="output.ready", payload=SimpleNamespace(target_umo="other:FriendMessage:2", source="tool", content="ignore"))
            yield SimpleNamespace(type="output.ready", payload=SimpleNamespace(target_umo="qq:FriendMessage:1", source="reply", content="plain-reply"))
            yield SimpleNamespace(type="output.ready", payload=SimpleNamespace(target_umo="qq:FriendMessage:1", source="tool", content="tool-media"))

        async def result(self):
            return SimpleNamespace(status=_Status.COMPLETED, error=None, reason="completed")

    ctx = SimpleNamespace(
        conversation_manager=SimpleNamespace(get_curr_conversation_id=AsyncMock(return_value="cid-1")),
        agent=SimpleNamespace(run_turn=AsyncMock(return_value=_FakeRunSuccess())),
        send_message=AsyncMock(side_effect=lambda umo, chain: sent.append((umo, chain)) or True),
    )
    plugin, db = _make_relay_plugin(tmp_path, ctx)
    try:
        assert await plugin._relay_report(task, report, "result", "key-1") is True
        assert sent == [("qq:FriendMessage:1", "CHAIN:tool-media")]
        assert db.execute("SELECT 1 FROM receipts WHERE id = ?", ("key-1",)).fetchone() is not None

        # (b) FAILED turn raises RuntimeError so EffectQueue retries instead of swallowing
        class _FakeRunFailed:
            async def events(self):
                if False:
                    yield

            async def result(self):
                return SimpleNamespace(status=_Status.FAILED, error=SimpleNamespace(message="provider 503"), reason="failed")

        ctx.agent.run_turn = AsyncMock(return_value=_FakeRunFailed())
        with pytest.raises(RuntimeError, match="provider 503"):
            await plugin._relay_report(task, report, "result", "key-fail")
        assert db.execute("SELECT 1 FROM receipts WHERE id = ?", ("key-fail",)).fetchone() is None

        # (c) CANCELLED turn returns False without raising
        class _FakeRunCancelled:
            async def events(self):
                if False:
                    yield

            async def result(self):
                return SimpleNamespace(status=_Status.CANCELLED, error=None, reason="cancelled")

        ctx.agent.run_turn = AsyncMock(return_value=_FakeRunCancelled())
        assert await plugin._relay_report(task, report, "result", "key-cancel") is False

        # (d) Epoch invalidated mid-delivery stops sending remaining outputs
        active_epochs = {1}
        plugin.registry = SimpleNamespace(epoch_active=lambda umo, ep: ep in active_epochs)
        sent_mid: list = []

        async def _send_and_invalidate(umo, chain):
            sent_mid.append(chain)
            active_epochs.clear()  # Simulate /new or /reset during first send
            return True

        class _FakeRunTwoOutputs:
            async def events(self):
                yield SimpleNamespace(type="output.ready", payload=SimpleNamespace(target_umo="qq:FriendMessage:1", source="tool", content="msg-1"))
                yield SimpleNamespace(type="output.ready", payload=SimpleNamespace(target_umo="qq:FriendMessage:1", source="tool", content="msg-2"))

            async def result(self):
                return SimpleNamespace(status=_Status.COMPLETED, error=None, reason="completed")

        ctx.agent.run_turn = AsyncMock(return_value=_FakeRunTwoOutputs())
        ctx.send_message = AsyncMock(side_effect=_send_and_invalidate)
        assert await plugin._relay_report(task, report, "result", "key-mid") is True
        assert sent_mid == ["CHAIN:msg-1"]
        assert db.execute("SELECT 1 FROM receipts WHERE id = ?", ("key-mid",)).fetchone() is not None
    finally:
        db.close()


@pytest.mark.asyncio
async def test_on_main_llm_request_v430_maid_notification_hook(tmp_path):
    ctx = SimpleNamespace(
        conversation_manager=SimpleNamespace(get_curr_conversation_id=AsyncMock(return_value="cid-1")),
        get_llm_tool_manager=lambda: SimpleNamespace(func_list=[]),
    )
    active_epochs = {1}
    plugin, db = _make_relay_plugin(tmp_path, ctx, active_epochs=active_epochs)
    try:
        note = {"epoch": 1, "conversation_id": "cid-1", "summary": "[管家任务通知] ok", "instruction": "请简短转述"}
        stopped = {"value": False}
        event = SimpleNamespace(
            unified_msg_origin="qq:FriendMessage:1",
            platform_meta=SimpleNamespace(support_proactive_message=True),
            get_extra=lambda key, default=None: {"maid_notification": note} if key == "agent_metadata" else default,
            stop_event=lambda: stopped.__setitem__("value", True),
        )
        req = SimpleNamespace(contexts=[], extra_user_content_parts=[], func_tool=None)

        await plugin._on_main_llm_request(event, req)
        assert stopped["value"] is False
        assert req.contexts == [{"role": "assistant", "content": "[管家任务通知] ok"}]
        assert len(req.extra_user_content_parts) == 1
        assert [t.name for t in req.func_tool.tools] == ["send_message_to_user"]

        # Stale epoch stops the relay event
        active_epochs.clear()
        await plugin._on_main_llm_request(event, req)
        assert stopped["value"] is True
    finally:
        db.close()


@pytest.mark.asyncio
async def test_relay_v429_legacy_path_when_agent_service_absent(tmp_path, monkeypatch):
    """验证无 context.agent.run_turn（AstrBot <=4.29）时自动走 _relay_report_v429 路径。"""
    from contextlib import asynccontextmanager

    sent_messages: list = []
    persisted_calls: list = []
    updated_histories: list = []
    conv_obj = SimpleNamespace(history=json.dumps([{"role": "user", "content": "帮我查一下"}]))

    class _FakeConvMgr:
        async def get_curr_conversation_id(self, umo):
            return "cid-429"

        async def get_conversation(self, umo, cid):
            return conv_obj

        async def update_conversation(self, umo, cid, history=None):
            updated_histories.append(history)

    class _FakeSendTool:
        name = "send_message_to_user"
        active = True

    class _FakeRunner:
        def __init__(self):
            self._done = False

        def done(self):
            return self._done

        async def step(self):
            self._done = True
            if False:
                yield

        def get_final_llm_resp(self):
            return SimpleNamespace(completion_text="大小姐转述完毕")

        def request_stop(self):
            self._done = True

    class _FakeCronEvent:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self._has_send_oper = False

    @asynccontextmanager
    async def _fake_lock(_umo):
        yield

    async def _fake_build_main_agent(*, event, plugin_context, config, req):
        return SimpleNamespace(agent_runner=_FakeRunner(), provider_request=req)

    async def _fake_persist(conv_mgr, *, event, req, summary_note):
        persisted_calls.append(summary_note)
        conv_obj.history = json.dumps([{"role": "assistant", "content": summary_note}])

    monkeypatch.setattr(
        "astrbot_plugin_maid_agent.main.resolve_legacy_relay_api",
        lambda: {
            "MainAgentBuildConfig": lambda **kw: SimpleNamespace(**kw),
            "build_main_agent": _fake_build_main_agent,
            "CronMessageEvent": _FakeCronEvent,
            "persist_agent_history": _fake_persist,
            "SendMessageToUserTool": _FakeSendTool,
            "MessageSession": SimpleNamespace(from_str=lambda u: SimpleNamespace(message_type="FriendMessage")),
            "ProviderRequest": lambda: SimpleNamespace(conversation=None, contexts=[], prompt="", func_tool=None),
            "active_event_registry": SimpleNamespace(
                register=Mock(), register_agent_stop_callback=Mock(), unregister=Mock()
            ),
            "session_lock_manager": SimpleNamespace(acquire_lock=_fake_lock),
        },
    )

    ctx = SimpleNamespace(
        conversation_manager=_FakeConvMgr(),
        get_llm_tool_manager=lambda: SimpleNamespace(get_builtin_tool=lambda cls: cls()),
        get_config=lambda umo=None: {"agent_runner": {"config": {"misc": {"tool_call_timeout": 30}}}},
        send_message=AsyncMock(side_effect=lambda umo, chain: sent_messages.append((umo, chain)) or True),
    )
    plugin, db = _make_relay_plugin(tmp_path, ctx)
    try:
        task = {"taskId": "t429", "umo": "qq:FriendMessage:429", "conversationId": "cid-429", "epoch": 1, "description": "查资料"}
        report = {"state": "ready", "summary": "结果 OK"}

        assert compat.has_agent_turn_service(ctx) is False
        assert await plugin._relay_report(task, report, "result", "key-429") is True
        assert len(sent_messages) == 1
        assert len(persisted_calls) == 1
        assert "大小姐转述完毕" in persisted_calls[0]
        assert len(updated_histories) == 1
        assert updated_histories[0][-1]["_maid_notification_id"] == "key-429"
        assert db.execute("SELECT 1 FROM receipts WHERE id = ?", ("key-429",)).fetchone() is not None
    finally:
        db.close()
