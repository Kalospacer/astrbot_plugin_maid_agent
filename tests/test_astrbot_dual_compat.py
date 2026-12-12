"""AstrBot 4.29.x 与 4.30.x 双版本兼容矩阵测试。"""

from __future__ import annotations

import ast
import asyncio
import json
import os
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock
from uuid import NAMESPACE_URL, uuid4, uuid5

import pytest
from astrbot_plugin_maid_agent import astrbot_compat as compat
from astrbot_plugin_maid_agent.config import MAID_AGENT_PERSONA, MaidModeConfig
from astrbot_plugin_maid_agent.harness.api import ApiProxy
from astrbot_plugin_maid_agent.harness.chat_dispatch import ChatRuntime
from astrbot_plugin_maid_agent.harness.db import Database
from astrbot_plugin_maid_agent.harness.drivers import DriverRegistry, SessionDriver
from astrbot_plugin_maid_agent.harness.events_shim import MaidAgentEvent, identity_from_event
from astrbot_plugin_maid_agent.harness.rpc import RPC_ERROR_CODES, RpcError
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

_FORBIDDEN_LEGACY_MODULES = frozenset(
    {
        "astrbot.core.astr_agent_tool_exec",
        "astrbot.core.utils.history_saver",
        "astrbot.core.astr_main_agent",
        "astrbot.core.cron.events",
        "astrbot.core.tools.message_tools",
        "astrbot.core.tools.computer_tools",
        "astrbot.core.tools",
    }
)
_EXCLUDED_SCAN_DIRS = frozenset(
    {
        "webui",
        "tests",
        "venv",
        "env",
        "node_modules",
        "__pycache__",
        "build",
        "dist",
        "site-packages",
    }
)


def _find_forbidden_imports(source: str, label: str) -> list[str]:
    tree = ast.parse(source, filename=label)
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            if node.module in _FORBIDDEN_LEGACY_MODULES or any(
                node.module.startswith(f"{mod}.") for mod in _FORBIDDEN_LEGACY_MODULES
            ):
                violations.append(f"{label}:{node.lineno} from {node.module}")
            for alias in node.names:
                qualified = f"{node.module}.{alias.name}"
                if qualified in _FORBIDDEN_LEGACY_MODULES or any(
                    qualified.startswith(f"{mod}.") for mod in _FORBIDDEN_LEGACY_MODULES
                ):
                    violations.append(f"{label}:{node.lineno} from {node.module} import {alias.name}")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in _FORBIDDEN_LEGACY_MODULES or any(
                    alias.name.startswith(f"{mod}.") for mod in _FORBIDDEN_LEGACY_MODULES
                ):
                    violations.append(f"{label}:{node.lineno} import {alias.name}")
    return violations


# ---------------------------------------------------------------------------
# 1. Static import hygiene & real plugin import
# ---------------------------------------------------------------------------


def test_no_direct_removed_astrbot_imports_outside_compat():
    """6 处 4.30 移除/搬迁的模块导入必须全部集中在 astrbot_compat.py 内。"""
    violations: list[str] = []
    scanned = 0
    for root, dirnames, filenames in os.walk(PLUGIN_ROOT):
        dirnames[:] = sorted(
            d for d in dirnames if d not in _EXCLUDED_SCAN_DIRS and not d.startswith(".")
        )
        for filename in sorted(filenames):
            if not filename.endswith(".py") or filename == "astrbot_compat.py":
                continue
            path = Path(root) / filename
            scanned += 1
            rel = str(path.relative_to(PLUGIN_ROOT))
            violations.extend(_find_forbidden_imports(path.read_text(encoding="utf-8"), rel))
    assert scanned >= 5
    assert violations == []
    # Also verify parent-package re-export imports are caught by the AST checker.
    assert _find_forbidden_imports("from astrbot.core import astr_main_agent\n", "synthetic.py")
    assert _find_forbidden_imports("from astrbot.core.tools import computer_tools\n", "synthetic.py")


def test_compat_import_helpers_propagate_broken_transitive_dependencies(monkeypatch):
    """Present candidate modules with broken transitive imports must propagate, not return None."""
    present_mod = types.ModuleType("fake_present_mod")
    present_mod.present_attr = "ok"
    monkeypatch.setitem(sys.modules, "fake_present_mod", present_mod)

    real_import = compat.importlib.import_module

    def _fake_import(name: str, package=None):
        if name == "fake_missing_pkg.sub":
            raise ModuleNotFoundError("No module named 'fake_missing_pkg'", name="fake_missing_pkg")
        if name == "fake_broken_mod":
            raise ModuleNotFoundError("No module named 'missing_transitive_dep'", name="missing_transitive_dep")
        return real_import(name, package)

    monkeypatch.setattr(compat.importlib, "import_module", _fake_import)

    # Missing parent package falls through to the next candidate.
    assert compat._import_attr((("fake_missing_pkg.sub", "X"), ("fake_present_mod", "present_attr"))) == "ok"
    # Missing export on a present module falls through to the next candidate.
    assert compat._import_attr((("fake_present_mod", "absent_attr"), ("fake_present_mod", "present_attr"))) == "ok"
    assert compat._import_attr((("fake_present_mod", "absent_attr"),), required=False) is None
    # Transitive dependency failure inside a present module must NOT be swallowed.
    with pytest.raises(ModuleNotFoundError, match="missing_transitive_dep"):
        compat._import_attr((("fake_broken_mod", "filter_tools"),), required=False)
    with pytest.raises(ModuleNotFoundError, match="missing_transitive_dep"):
        compat._import_module(("fake_broken_mod",), required=False)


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
            config_id=str(uuid5(NAMESPACE_URL, f"astrbot:maid-default-worker:{name}")),
            name=name,
            runtime="astrbot",
            enabled=True,
            config={"persona": {"system_prompt": persona, "tools": []}},
        ),
    )
    store = _FakeAgentConfigStore()
    ctx = _v430_context(store)
    cfg = MaidModeConfig()

    assert await ensure_default_subagent(ctx, cfg) is True
    assert len(store.items) == 1
    assert store.items[0].name == cfg.default_agent_name
    assert store.items[0].config["persona"]["tools"] == []

    # Disabled existing entry must NOT be overwritten
    store.items[0].enabled = False
    store.items[0].name = "existing_butler"
    assert await ensure_default_subagent(ctx, cfg) is False
    assert await ensure_default_subagent(store, cfg) is False
    assert len(store.items) == 1
    assert store.items[0].name == "existing_butler"


@pytest.mark.asyncio
async def test_ensure_default_worker_v430_real_sqlite_store_when_available(tmp_path):
    """在真实 AstrBot 4.30 环境下验证真实 SQLite AgentConfigStore 读写与最小权限默认工具集。"""
    try:
        from astrbot.core.agent.config_store import AgentConfigStore
    except ModuleNotFoundError as exc:
        if compat._is_missing_module_error(exc, "astrbot.core.agent.config_store"):
            pytest.skip("当前环境为 AstrBot <=4.29，无 AgentConfigStore")
        raise
    from astrbot.core.db.sqlite import SQLiteDatabase

    db = SQLiteDatabase(str(tmp_path / "astrbot.db"))
    await db.initialize()
    try:
        store = AgentConfigStore(db)
        cfg = MaidModeConfig()
        assert await ensure_default_subagent(store, cfg) is True
        (worker,) = await store.list()
        assert worker.name == cfg.default_agent_name
        assert worker.config["persona"]["tools"] == []

        edited = worker.model_copy(update={"enabled": False, "name": "现有管家"})
        await store.save(edited)
        assert await ensure_default_subagent(store, cfg) is False
        assert await store.list() == [edited]
    finally:
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_ensure_default_worker_v429_orchestrator_idempotent_rollback_and_concurrency():
    saved_calls = []

    class _FakeCfg(dict):
        def save_config(self):
            saved_calls.append(json.loads(json.dumps(dict(self))))

    raw_cfg = _FakeCfg({"subagent_orchestrator": {"agents": []}})
    fail_once = {"remaining": 1}

    async def _reload(orch_cfg):
        if fail_once["remaining"] > 0:
            fail_once["remaining"] -= 1
            raise RuntimeError("transient reload error")
        orchestrator.handoffs = [
            SimpleNamespace(
                provider_id=None,
                agent=SimpleNamespace(name=orch_cfg["agents"][0]["name"], instructions="p", tools=[]),
            )
        ]

    orchestrator = SimpleNamespace(
        handoffs=[],
        reload_from_config=AsyncMock(side_effect=_reload),
    )
    ctx = SimpleNamespace(
        subagent_orchestrator=orchestrator,
        get_config=lambda: raw_cfg,
    )
    cfg = MaidModeConfig(default_agent_name="butler")

    # First call fails reload -> rolls back saved default entry so next dispatch recovers.
    assert await ensure_default_subagent(ctx, cfg) is False
    assert raw_cfg["subagent_orchestrator"]["agents"] == []
    assert orchestrator.handoffs == []

    # Subsequent dispatch retries and succeeds with least-privilege tools=[].
    assert await ensure_default_subagent(ctx, cfg) is True
    assert len(raw_cfg["subagent_orchestrator"]["agents"]) == 1
    assert raw_cfg["subagent_orchestrator"]["agents"][0]["name"] == "butler"
    assert raw_cfg["subagent_orchestrator"]["agents"][0]["tools"] == []
    assert len(orchestrator.handoffs) == 1

    # Second call after success is idempotent.
    saves_before = len(saved_calls)
    assert await ensure_default_subagent(ctx, cfg) is False
    assert len(saved_calls) == saves_before

    # Pre-existing (even disabled/unloaded) worker is never overwritten or reloaded.
    admin_cfg = _FakeCfg({"subagent_orchestrator": {"agents": [{"name": "admin_worker", "enabled": False}]}})
    admin_orch = SimpleNamespace(handoffs=[], reload_from_config=AsyncMock())
    admin_ctx = SimpleNamespace(subagent_orchestrator=admin_orch, get_config=lambda: admin_cfg)
    assert await ensure_default_subagent(admin_ctx, cfg) is False
    assert admin_cfg["subagent_orchestrator"]["agents"] == [{"name": "admin_worker", "enabled": False}]
    admin_orch.reload_from_config.assert_not_awaited()

    # Initial save_config() failure restores prior in-memory config so the next dispatch recovers.
    save_fail_cfg = _FakeCfg({"subagent_orchestrator": {"agents": []}})
    fail_once = {"boom": True}

    def _flaky_save():
        if fail_once["boom"]:
            fail_once["boom"] = False
            raise OSError("disk temporarily full")

    save_fail_cfg.save_config = _flaky_save
    save_fail_orch = SimpleNamespace(handoffs=[], reload_from_config=AsyncMock())
    save_fail_ctx = SimpleNamespace(subagent_orchestrator=save_fail_orch, get_config=lambda: save_fail_cfg)
    assert await ensure_default_subagent(save_fail_ctx, cfg) is False
    assert save_fail_cfg["subagent_orchestrator"]["agents"] == []
    assert await ensure_default_subagent(save_fail_ctx, cfg) is True
    assert len(save_fail_cfg["subagent_orchestrator"]["agents"]) == 1
    save_fail_orch.reload_from_config.assert_awaited_once()

    # Cancelled reload also rolls back saved config and preserves CancelledError semantics.
    cancel_cfg = _FakeCfg({"subagent_orchestrator": {"agents": []}})
    cancel_orch = SimpleNamespace(
        handoffs=[],
        reload_from_config=AsyncMock(side_effect=asyncio.CancelledError()),
    )
    cancel_ctx = SimpleNamespace(subagent_orchestrator=cancel_orch, get_config=lambda: cancel_cfg)
    with pytest.raises(asyncio.CancelledError):
        await ensure_default_subagent(cancel_ctx, cfg)
    assert cancel_cfg["subagent_orchestrator"]["agents"] == []

    # Concurrent calls serialize: first reload fails after second call starts, so the
    # second call must wait for rollback, retry initialization, and install the worker.
    conc_cfg = _FakeCfg({"subagent_orchestrator": {"agents": []}})
    reload_gate = asyncio.Event()
    reload_started = asyncio.Event()
    reload_attempt = {"n": 0}

    async def _slow_then_recover(_orch_cfg):
        reload_attempt["n"] += 1
        if reload_attempt["n"] == 1:
            reload_started.set()
            await reload_gate.wait()
            raise RuntimeError("transient reload failure")

    conc_orch = SimpleNamespace(
        handoffs=[],
        reload_from_config=AsyncMock(side_effect=_slow_then_recover),
    )
    conc_ctx = SimpleNamespace(subagent_orchestrator=conc_orch, get_config=lambda: conc_cfg)
    t1 = asyncio.create_task(ensure_default_subagent(conc_ctx, cfg))
    t2 = None
    try:
        wait_started = asyncio.create_task(reload_started.wait())
        done, pending = await asyncio.wait(
            {wait_started, t1},
            timeout=2.0,
            return_when=asyncio.FIRST_COMPLETED,
        )
        for p in pending:
            if p is wait_started:
                p.cancel()
        assert wait_started in done, "first ensure_default_subagent did not reach reload_from_config"
        t2 = asyncio.create_task(ensure_default_subagent(conc_ctx, cfg))
        await asyncio.sleep(0)
        assert not t2.done(), "second call must wait for the per-orchestrator lock"
        reload_gate.set()
        r1, r2 = await asyncio.gather(t1, t2)
        assert (r1, r2) == (False, True)
        assert conc_orch.reload_from_config.await_count == 2
        assert len(conc_cfg["subagent_orchestrator"]["agents"]) == 1
    finally:
        reload_gate.set()
        for task_obj in (t1, t2):
            if task_obj is not None and not task_obj.done():
                task_obj.cancel()
                with pytest.raises((asyncio.CancelledError, Exception)):
                    await task_obj


@pytest.mark.asyncio
async def test_resolve_worker_v430_persona_dashboard_migrated_and_ambiguity():
    linked = _FakeStoredConfig(
        config_id=str(uuid4()),
        name="Butler",
        config={
            "model": {"provider_id": "p-butler"},
            "persona": {"persona_id": "butler_p"},
        },
    )
    dashboard_no_persona = _FakeStoredConfig(
        config_id=str(uuid4()),
        name="dashboard_worker",
        config={
            "model": {"provider_id": "p-dash"},
            "persona": {"persona_id": ""},
        },
    )
    migrated = _FakeStoredConfig(
        config_id=str(uuid5(NAMESPACE_URL, "astrbot:agent-config:migrated_maid")),
        name="migrated_maid",
        config={
            "model": {"provider_id": "preserved"},
            "persona": {"persona_id": ""},
        },
    )
    missing_persona = _FakeStoredConfig(
        config_id=str(uuid4()),
        name="broken_maid",
        config={"persona": {"persona_id": "ghost_persona"}},
    )
    upper_research = _FakeStoredConfig(
        config_id=str(uuid4()),
        name="Research",
        config={"model": {"provider_id": "p-upper"}, "persona": {"system_prompt": "Upper", "tools": ["tool_u"]}},
    )
    lower_research = _FakeStoredConfig(
        config_id=str(uuid4()),
        name="research",
        config={"model": {"provider_id": "p-lower"}, "persona": {"system_prompt": "Lower", "tools": ["tool_l"]}},
    )
    dup_a = _FakeStoredConfig(
        config_id=str(uuid4()),
        name="dup_maid",
        config={"persona": {"system_prompt": "A", "tools": []}},
    )
    dup_b = _FakeStoredConfig(
        config_id=str(uuid4()),
        name="dup_maid",
        config={"persona": {"system_prompt": "B", "tools": []}},
    )
    store = _FakeAgentConfigStore(
        [linked, dashboard_no_persona, migrated, missing_persona, upper_research, lower_research, dup_a, dup_b]
    )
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

    # Native 4.30 Dashboard worker without persona override runs with least-privilege tools=[] (never None)
    dash_spec, dash_name = await compat.resolve_worker(ctx, "dashboard_worker", default_persona=MAID_AGENT_PERSONA)
    assert dash_name == "dashboard_worker"
    assert dash_spec.provider_id == "p-dash"
    assert dash_spec.tools == []
    assert dash_spec.system_prompt == MAID_AGENT_PERSONA

    # Case-distinct workers each resolve to their own exact configuration
    up_spec, up_name = await compat.resolve_worker(ctx, "Research")
    low_spec, low_name = await compat.resolve_worker(ctx, "research")
    assert (up_name, up_spec.provider_id, up_spec.tools) == ("Research", "p-upper", ["tool_u"])
    assert (low_name, low_spec.provider_id, low_spec.tools) == ("research", "p-lower", ["tool_l"])

    # Ambiguous case-insensitive query and exact duplicate names fail cleanly instead of picking silently
    with pytest.raises(ValueError, match="歧义"):
        await compat.resolve_worker(ctx, "RESEARCH")
    with pytest.raises(ValueError, match="同名"):
        await compat.resolve_worker(ctx, "dup_maid")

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
            _FakeStoredConfig(config_id="c3", name="Research", config={"persona": {"tools": []}}),
            _FakeStoredConfig(config_id="c4", name="research", config={"persona": {"tools": []}}),
            _FakeStoredConfig(config_id="c5", name="dup_worker", config={"persona": {"tools": []}}),
            _FakeStoredConfig(config_id="c6", name="dup_worker", config={"persona": {"tools": []}}),
        ])
        ctx_430 = _v430_context(cfg_store)
        ctx_430.get_current_chat_provider_id = AsyncMock(return_value="p-default")
        ctx_430.get_all_providers = lambda: []
        registry_430 = DriverRegistry(
            ctx_430,
            store,
            mux,
            host,
            MaidModeConfig(allowed_agent_names=["butler", "other", "Research", "research", "dup_worker"]),
        )
        api_430 = ApiProxy(store=store, registry=registry_430, config_holder=SimpleNamespace())
        presets_430 = await api_430.preset_list({})
        # Ambiguous exact-duplicate worker is excluded; case-distinct exact names stay selectable.
        assert [p["id"] for p in presets_430["presets"]] == ["Research", "butler", "research"]

        # Typed not-found error still appends allowed agents even when missing name contains "同名".
        registry_no_fb = DriverRegistry(
            ctx_430,
            store,
            mux,
            host,
            MaidModeConfig(default_agent_name="nonexistent_default", allowed_agent_names=["butler", "Research"]),
        )
        with pytest.raises(ValueError, match="可用 agents:"):
            await registry_no_fb.resolve_worker("不存在的同名管家")
        # Ambiguous worker error does not get wrapped with "可用 agents:".
        with pytest.raises(ValueError, match="同名") as amb_exc:
            await registry_430.resolve_worker("dup_worker")
        assert "可用 agents:" not in str(amb_exc.value)

        log = store.create_session(meta={"umo": "u:1", "agentName": "butler"})
        models = await api_430.session_models({"sessionId": log.session_id})
        assert models["current"]["provider"] == "p-430"

        # preset_select rechecks session existence & turn/start after awaiting store.list()
        # so concurrent session_prompt or session_delete cannot race.
        list_entered = asyncio.Event()
        release_list = asyncio.Event()

        async def _slow_list():
            list_entered.set()
            await release_list.wait()
            return [
                _FakeStoredConfig(config_id="c1", name="butler", config={"persona": {"tools": []}}),
                _FakeStoredConfig(config_id="c2", name="research", config={"persona": {"tools": []}}),
            ]

        cfg_store.list = _slow_list
        registry_430.config = MaidModeConfig(allowed_agent_names=["butler", "research"])
        driver = registry_430.attach(log.session_id)
        driver.agent_name = "butler"

        select_task = asyncio.create_task(
            api_430.preset_select({"sessionId": log.session_id, "agentPreset": "research"})
        )
        try:
            wait_entered = asyncio.create_task(list_entered.wait())
            done, pending = await asyncio.wait(
                {wait_entered, select_task},
                timeout=2.0,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for p in pending:
                if p is wait_entered:
                    p.cancel()
            assert wait_entered in done, "preset_select did not reach store.list()"
            log.append("turn/start", {"turn": 1})
            release_list.set()
            with pytest.raises(RpcError) as exc_info:
                await select_task
            assert exc_info.value.code == "agent-preset-locked"
            assert log.load_meta()["agentName"] == "butler"
            assert driver.agent_name == "butler"
        finally:
            release_list.set()
            if not select_task.done():
                select_task.cancel()
                with pytest.raises((asyncio.CancelledError, Exception)):
                    await select_task

        # If the session is deleted while preset enumeration awaits, preset_select rejects cleanly.
        log_del = store.create_session(meta={"umo": "u:2", "agentName": "butler"})
        list_entered.clear()
        release_list.clear()
        del_task = asyncio.create_task(
            api_430.preset_select({"sessionId": log_del.session_id, "agentPreset": "research"})
        )
        try:
            wait_entered = asyncio.create_task(list_entered.wait())
            done, pending = await asyncio.wait(
                {wait_entered, del_task},
                timeout=2.0,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for p in pending:
                if p is wait_entered:
                    p.cancel()
            assert wait_entered in done
            store.delete_session(log_del.session_id)
            release_list.set()
            with pytest.raises(RpcError) as del_exc:
                await del_task
            assert del_exc.value.code == "session-not-found"
        finally:
            release_list.set()
            if not del_task.done():
                del_task.cancel()
                with pytest.raises((asyncio.CancelledError, Exception)):
                    await del_task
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

    # When computer_use_runtime is omitted, build_child_toolset defaults to "none"
    # (matching _collect_available_tool_names) so local shell/file tools are never silently attached.
    ctx_unset_rt = SimpleNamespace(
        get_llm_tool_manager=lambda: mgr,
        get_config=lambda umo=None: {"provider_settings": {}},
    )
    ts_unset = build_child_toolset(
        ctx_unset_rt, selection=None, event=non_proactive_event, umo="u:1", agent_name="butler", memory_agent_names=None
    )
    assert "astrbot_file_read_tool" not in {t.name for t in ts_unset.tools}


def test_resolve_selected_tools_excludes_session_filtered_direct_function_tool(monkeypatch):
    """Direct FunctionTool selections from session-excluded plugins must not reach workers."""
    allowed_tool = compat.FunctionTool(name="allowed_tool", description="", parameters={})
    excluded_tool = compat.FunctionTool(name="excluded_tool", description="", parameters={})
    candidates = [allowed_tool]

    # 1. Active AstrBot 4.30 resolve_tools path
    selected_430 = compat.resolve_selected_tools([allowed_tool, excluded_tool], candidates)
    assert [t.name for t in selected_430] == ["allowed_tool"]

    # 2. Legacy 4.29 fallback path (resolve_tools absent)
    real_import_attr = compat._import_attr

    def _no_resolve_tools(cands, *, required=True):
        if any(attr == "resolve_tools" for _, attr in cands):
            return None
        return real_import_attr(cands, required=required)

    monkeypatch.setattr(compat, "_import_attr", _no_resolve_tools)
    fake_mgr = SimpleNamespace(get_func=lambda name: excluded_tool if name == "excluded_tool" else None)
    selected_429 = compat.resolve_selected_tools(
        [allowed_tool, excluded_tool, "excluded_tool"], candidates, tool_mgr=fake_mgr
    )
    assert [t.name for t in selected_429] == ["allowed_tool"]


def test_build_child_toolset_source_qualified_selection_preserves_duplicate_names(monkeypatch):
    """Two active registrations sharing a model name stay distinct until after source-qualified resolution."""
    try:
        from astrbot.core.resource_settings import ResourceRef
        from astrbot.core.star.star_handler import star_map
    except ModuleNotFoundError as exc:
        if compat._is_missing_module_error(exc, "astrbot.core.resource_settings"):
            pytest.skip("AstrBot <=4.29 无 source-qualified ResourceRef")
        raise

    first_tool = compat.FunctionTool(
        name="shared_search",
        description="from alpha",
        parameters={},
        handler_module_path="data.plugins.plugin_alpha.main",
    )
    second_tool = compat.FunctionTool(
        name="shared_search",
        description="from beta",
        parameters={},
        handler_module_path="data.plugins.plugin_beta.main",
    )
    first_tool.resource_ref = ResourceRef("tool", "plugin", "plugin_alpha", "shared_search")
    second_tool.resource_ref = ResourceRef("tool", "plugin", "plugin_beta", "shared_search")
    report_tool = compat.FunctionTool(name="maid_report", description="", parameters={})

    class _DupToolMgr:
        def __init__(self, funcs):
            self.func_list = list(funcs)

        def get_full_tool_set(self):
            # Matches AstrBot 4.30 FunctionToolManager.get_full_tool_set():
            # ToolSet.add_tool overwrites earlier active registrations with the same name.
            ts = compat.ToolSet()
            for tool in self.func_list:
                ts.add_tool(tool)
            return ts

        def get_registered_tools(self):
            return list(self.func_list)

        def get_func(self, name):
            return next((t for t in self.func_list if t.name == name), None)

    mgr = _DupToolMgr([first_tool, second_tool, report_tool])
    assert mgr.get_full_tool_set().get_tool("shared_search") is second_tool

    ctx = SimpleNamespace(
        get_llm_tool_manager=lambda: mgr,
        get_config=lambda umo=None: {"provider_settings": {"computer_use_runtime": "none"}},
    )
    event = SimpleNamespace(
        plugins_name=None,
        platform_meta=SimpleNamespace(support_proactive_message=False),
    )
    # Explicitly select the FIRST registration (plugin_alpha), which get_full_tool_set() drops.
    selection_alpha = [
        {"kind": "tool", "source": "plugin", "source_id": "plugin_alpha", "items": ["shared_search"]}
    ]
    child_ts = build_child_toolset(
        ctx, selection=selection_alpha, event=event, umo="u:1", agent_name="butler", memory_agent_names=None
    )
    picked_alpha = child_ts.get_tool("shared_search")
    assert picked_alpha is first_tool
    assert picked_alpha.description == "from alpha"

    # When the last registration (plugin_beta) is disabled for this session, filtering before
    # model-name deduplication still recovers plugin_alpha's registration.
    monkeypatch.setitem(
        star_map,
        "data.plugins.plugin_alpha.main",
        SimpleNamespace(name="plugin_alpha", reserved=False),
    )
    monkeypatch.setitem(
        star_map,
        "data.plugins.plugin_beta.main",
        SimpleNamespace(name="plugin_beta", reserved=False),
    )
    alpha_only_event = SimpleNamespace(
        plugins_name=["plugin_alpha"],
        platform_meta=SimpleNamespace(support_proactive_message=False),
    )
    recovered_ts = build_child_toolset(
        ctx,
        selection=None,
        event=alpha_only_event,
        umo="u:1",
        agent_name="butler",
        memory_agent_names=None,
    )
    assert recovered_ts.get_tool("shared_search") is first_tool

    # Legacy hosts without get_registered_tools() fall back cleanly to get_full_tool_set().
    class _LegacyFullOnlyMgr:
        def __init__(self, funcs):
            self.func_list = list(funcs)

        def get_full_tool_set(self):
            ts = compat.ToolSet()
            for tool in self.func_list:
                ts.add_tool(tool)
            return ts

        def get_func(self, name):
            return next((t for t in self.func_list if t.name == name), None)

    legacy_ctx = SimpleNamespace(
        get_llm_tool_manager=lambda: _LegacyFullOnlyMgr([first_tool, second_tool, report_tool]),
        get_config=lambda umo=None: {"provider_settings": {"computer_use_runtime": "none"}},
    )
    legacy_ts = build_child_toolset(
        legacy_ctx,
        selection=["shared_search"],
        event=event,
        umo="u:1",
        agent_name="butler",
        memory_agent_names=None,
    )
    assert legacy_ts.get_tool("shared_search") is second_tool


def test_plugin_named_send_message_kept_and_legacy_builtin_resolved_when_runtime_none(monkeypatch):
    # A plugin tool named "send_message" must not be confused with AstrBot native delegation.
    plugin_send = compat.FunctionTool(
        name="send_message",
        description="plugin mailer",
        parameters={},
        handler_module_path="data.plugins.custom_mailer.main",
    )
    native_spawn = compat.FunctionTool(
        name="spawn_agent",
        description="native delegation",
        parameters={},
        handler_module_path="astrbot.core.astr_agent_runtime.tools.subagent",
    )
    builtin_file = compat.FunctionTool(
        name="astrbot_file_read_tool",
        description="builtin reader",
        parameters={},
        handler_module_path="astrbot.core.tools.computer_tools",
    )
    report_tool = compat.FunctionTool(name="maid_report", description="", parameters={})

    class _LegacyMgr:
        def __init__(self):
            self.func_list = [plugin_send, native_spawn, report_tool]

        def get_full_tool_set(self):
            return compat.ToolSet(list(self.func_list))

        def iter_builtin_tools(self):
            return [builtin_file]

        def get_func(self, name):
            return next((t for t in self.func_list if t.name == name), None)

    monkeypatch.setattr(compat, "_import_attr", lambda *_a, **_kw: None)
    mgr = _LegacyMgr()
    ctx = SimpleNamespace(
        get_llm_tool_manager=lambda: mgr,
        get_config=lambda umo=None: {"provider_settings": {"computer_use_runtime": "none"}},
    )
    event = SimpleNamespace(
        plugins_name=None,
        platform_meta=SimpleNamespace(support_proactive_message=False),
    )
    child_ts = build_child_toolset(
        ctx,
        selection=["send_message", "spawn_agent", "astrbot_file_read_tool"],
        event=event,
        umo="u:1",
        agent_name="butler",
        memory_agent_names=None,
    )
    assert child_ts.get_tool("send_message") is plugin_send
    assert child_ts.get_tool("spawn_agent") is None
    assert child_ts.get_tool("astrbot_file_read_tool") is builtin_file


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

        # Subsequent settings_schema() refresh without request_tools must preserve request-discovered tools
        # while still honoring maid tool exclusions.
        from astrbot_plugin_maid_agent.main import _ConfigHolder

        schema = _ConfigHolder(plugin).settings_schema()
        schema_options = schema["properties"]["native_tool_whitelist"]["options"]
        assert "req_extra_tool" in schema_options
        assert "maid_agent" not in schema_options
        assert "maid_deliver_file" not in schema_options

    # Unset computer_use_runtime defaults identically to "none" in both collector and builder.
    plugin_default = object.__new__(MaidAgent)
    plugin_default.context = SimpleNamespace(
        get_llm_tool_manager=lambda: SimpleNamespace(func_list=[]),
        get_config=lambda: {"provider_settings": {}},
    )
    plugin_default.maid_mode_config = MaidModeConfig()
    plugin_default.config = SimpleNamespace(schema={"native_tool_whitelist": {}})
    default_options = plugin_default._collect_available_tool_names()
    assert "astrbot_file_read_tool" not in default_options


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


async def _await_relay_with_watchdog(coro, *, watchdog_s: float = 3.0):
    """Run a relay coroutine under an independent watchdog so deadline regressions fail explicitly."""
    relay_task = asyncio.create_task(coro)
    done, _ = await asyncio.wait({relay_task}, timeout=watchdog_s)
    if relay_task not in done:
        relay_task.cancel()
        await asyncio.gather(relay_task, return_exceptions=True)
        pytest.fail(f"relay did not settle within independent watchdog ({watchdog_s}s)")
    return relay_task.result()


def test_relay_api_resolvers_match_current_host_runtime():
    """Invoke the real compatibility relay resolver without mocking against the live AstrBot host."""
    try:
        from astrbot.core.agent.config_store import AgentConfigStore  # noqa: F401
    except ModuleNotFoundError as exc:
        if not compat._is_missing_module_error(exc, "astrbot.core.agent.config_store"):
            raise
        legacy = compat.resolve_legacy_relay_api()
        expected_keys = {
            "MainAgentBuildConfig",
            "build_main_agent",
            "CronMessageEvent",
            "persist_agent_history",
            "SendMessageToUserTool",
            "MessageSession",
            "ProviderRequest",
            "active_event_registry",
            "session_lock_manager",
        }
        assert set(legacy.keys()) == expected_keys
        assert all(legacy[k] is not None for k in expected_keys)
    else:
        plain_input, turn_status, chain_from_content = compat.resolve_agent_turn_api()
        assert plain_input(text="ping") is not None
        assert hasattr(turn_status, "COMPLETED")
        assert hasattr(turn_status, "FAILED")
        assert hasattr(turn_status, "CANCELLED")
        assert callable(chain_from_content)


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

    # (a) Duplicate-text reply is deduplicated when tool already sent the same text; unrelated UMO
    #     filtered out; run_turn receives exact task UMO, conversation ID, and send_to_user=False.
    sent: list = []

    class _FakeRunSuccess:
        async def events(self):
            yield SimpleNamespace(type="output.ready", payload=SimpleNamespace(target_umo="other:FriendMessage:2", source="tool", content="ignore"))
            yield SimpleNamespace(type="output.ready", payload=SimpleNamespace(target_umo="qq:FriendMessage:1", source="reply", content="report-summary"))
            yield SimpleNamespace(type="output.ready", payload=SimpleNamespace(target_umo="qq:FriendMessage:1", source="tool", content="report-summary"))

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
        ctx.agent.run_turn.assert_awaited_once()
        run_turn_kwargs = ctx.agent.run_turn.await_args.kwargs
        assert run_turn_kwargs["umo"] == task["umo"]
        assert run_turn_kwargs["conversation_id"] == task["conversationId"]
        assert run_turn_kwargs["send_to_user"] is False
        assert sent == [("qq:FriendMessage:1", "CHAIN:report-summary")]
        assert db.execute("SELECT 1 FROM receipts WHERE id = ?", ("key-1",)).fetchone() is not None

        # (a2) File-only tool output does NOT discard the separate report reply text;
        #      text-only replies without tool outputs also remain intact.
        sent_file_and_reply: list = []

        class _FakeRunFileToolPlusReply:
            async def events(self):
                yield SimpleNamespace(
                    type="output.ready",
                    payload=SimpleNamespace(
                        target_umo="qq:FriendMessage:1",
                        source="tool",
                        content=[{"type": "file", "path": "/tmp/chart.png"}],
                    ),
                )
                yield SimpleNamespace(
                    type="output.ready",
                    payload=SimpleNamespace(
                        target_umo="qq:FriendMessage:1",
                        source="reply",
                        content=[{"type": "plain", "text": "管家询问：是否继续部署？"}],
                    ),
                )

            async def result(self):
                return SimpleNamespace(status=_Status.COMPLETED, error=None, reason="completed")

        ctx.agent.run_turn = AsyncMock(return_value=_FakeRunFileToolPlusReply())
        ctx.send_message = AsyncMock(side_effect=lambda umo, chain: sent_file_and_reply.append((umo, chain)) or True)
        assert await plugin._relay_report(task, report, "question", "key-file-and-reply") is True
        assert sent_file_and_reply == [
            ("qq:FriendMessage:1", "CHAIN:[{'type': 'file', 'path': '/tmp/chart.png'}]"),
            ("qq:FriendMessage:1", "CHAIN:[{'type': 'plain', 'text': '管家询问：是否继续部署？'}]"),
        ]

        # (a3) Tool output containing both file and the same reply text deduplicates the reply.
        sent_dedup_combo: list = []

        class _FakeRunToolTextAndFilePlusSameReply:
            async def events(self):
                yield SimpleNamespace(
                    type="output.ready",
                    payload=SimpleNamespace(
                        target_umo="qq:FriendMessage:1",
                        source="tool",
                        content=[
                            {"type": "plain", "text": "管家已完成图表生成。\n请查收附件。"},
                            {"type": "file", "path": "/tmp/chart.png"},
                        ],
                    ),
                )
                yield SimpleNamespace(
                    type="output.ready",
                    payload=SimpleNamespace(
                        target_umo="qq:FriendMessage:1",
                        source="reply",
                        content=[{"type": "plain", "text": "管家已完成图表生成。 请查收附件。"}],
                    ),
                )

            async def result(self):
                return SimpleNamespace(status=_Status.COMPLETED, error=None, reason="completed")

        ctx.agent.run_turn = AsyncMock(return_value=_FakeRunToolTextAndFilePlusSameReply())
        ctx.send_message = AsyncMock(side_effect=lambda umo, chain: sent_dedup_combo.append((umo, chain)) or True)
        assert await plugin._relay_report(task, report, "result", "key-tool-text-dedup") is True
        assert len(sent_dedup_combo) == 1
        assert "chart.png" in sent_dedup_combo[0][1]

        # (a4) Text-only reply path (no tool outputs) delivers the reply unchanged.
        sent_text_only: list = []

        class _FakeRunReplyOnly:
            async def events(self):
                yield SimpleNamespace(
                    type="output.ready",
                    payload=SimpleNamespace(
                        target_umo="qq:FriendMessage:1",
                        source="reply",
                        content=[{"type": "plain", "text": "纯文本转述完成"}],
                    ),
                )

            async def result(self):
                return SimpleNamespace(status=_Status.COMPLETED, error=None, reason="completed")

        ctx.agent.run_turn = AsyncMock(return_value=_FakeRunReplyOnly())
        ctx.send_message = AsyncMock(side_effect=lambda umo, chain: sent_text_only.append((umo, chain)) or True)
        assert await plugin._relay_report(task, report, "result", "key-reply-only") is True
        assert sent_text_only == [
            ("qq:FriendMessage:1", "CHAIN:[{'type': 'plain', 'text': '纯文本转述完成'}]")
        ]

        # (a5) Distinct reply that is only a substring of a tool message (or spans combined tools)
        #      must NOT be suppressed.
        sent_substring: list = []

        class _FakeRunSubstringReply:
            async def events(self):
                yield SimpleNamespace(
                    type="output.ready",
                    payload=SimpleNamespace(
                        target_umo="qq:FriendMessage:1",
                        source="tool",
                        content=[{"type": "plain", "text": "The request was not approved."}],
                    ),
                )
                yield SimpleNamespace(
                    type="output.ready",
                    payload=SimpleNamespace(
                        target_umo="qq:FriendMessage:1",
                        source="reply",
                        content=[{"type": "plain", "text": "approved."}],
                    ),
                )

            async def result(self):
                return SimpleNamespace(status=_Status.COMPLETED, error=None, reason="completed")

        ctx.agent.run_turn = AsyncMock(return_value=_FakeRunSubstringReply())
        ctx.send_message = AsyncMock(
            side_effect=lambda _umo, chain: sent_substring.append((_umo, chain)) or True
        )
        assert await plugin._relay_report(task, report, "result", "key-substring-keep") is True
        assert sent_substring == [
            ("qq:FriendMessage:1", "CHAIN:[{'type': 'plain', 'text': 'The request was not approved.'}]"),
            ("qq:FriendMessage:1", "CHAIN:[{'type': 'plain', 'text': 'approved.'}]"),
        ]

        sent_combined_distinct: list = []

        class _FakeRunCombinedToolTexts:
            async def events(self):
                yield SimpleNamespace(
                    type="output.ready",
                    payload=SimpleNamespace(
                        target_umo="qq:FriendMessage:1",
                        source="tool",
                        content=[{"type": "plain", "text": "Step 1 done."}],
                    ),
                )
                yield SimpleNamespace(
                    type="output.ready",
                    payload=SimpleNamespace(
                        target_umo="qq:FriendMessage:1",
                        source="tool",
                        content=[{"type": "plain", "text": "Step 2 done."}],
                    ),
                )
                yield SimpleNamespace(
                    type="output.ready",
                    payload=SimpleNamespace(
                        target_umo="qq:FriendMessage:1",
                        source="reply",
                        content=[{"type": "plain", "text": "Step 1 done. Step 2 done."}],
                    ),
                )

            async def result(self):
                return SimpleNamespace(status=_Status.COMPLETED, error=None, reason="completed")

        ctx.agent.run_turn = AsyncMock(return_value=_FakeRunCombinedToolTexts())
        ctx.send_message = AsyncMock(
            side_effect=lambda _umo, chain: sent_combined_distinct.append((_umo, chain)) or True
        )
        assert await plugin._relay_report(task, report, "result", "key-combined-keep") is True
        assert len(sent_combined_distinct) == 3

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

        # (d) COMPLETED run with zero deliverable outputs for task UMO must NOT record receipt
        class _FakeRunEmptyOutputs:
            async def events(self):
                yield SimpleNamespace(type="output.ready", payload=SimpleNamespace(target_umo="other:FriendMessage:9", source="reply", content="wrong-umo"))

            async def result(self):
                return SimpleNamespace(status=_Status.COMPLETED, error=None, reason="completed")

        ctx.agent.run_turn = AsyncMock(return_value=_FakeRunEmptyOutputs())
        with pytest.raises(RuntimeError, match="未产生可投递"):
            await plugin._relay_report(task, report, "result", "key-empty")
        assert db.execute("SELECT 1 FROM receipts WHERE id = ?", ("key-empty",)).fetchone() is None

        # (e) Stalled run.events() times out, cancels run, and raises TimeoutError for retry
        cancelled_stalled = {"called": False}

        class _FakeRunStalled:
            async def events(self):
                await asyncio.Event().wait()
                yield  # pragma: no cover

            async def result(self):
                return SimpleNamespace(status=_Status.COMPLETED, error=None, reason="completed")

            async def cancel(self):
                cancelled_stalled["called"] = True

        plugin._relay_turn_timeout_s = 0.05
        ctx.agent.run_turn = AsyncMock(return_value=_FakeRunStalled())
        with pytest.raises(TimeoutError, match="超时"):
            await _await_relay_with_watchdog(
                plugin._relay_report(task, report, "result", "key-timeout")
            )
        assert cancelled_stalled["called"] is True
        assert db.execute("SELECT 1 FROM receipts WHERE id = ?", ("key-timeout",)).fetchone() is None
        plugin._relay_turn_timeout_s = 180.0

        # (f) Partial send failure: retry resumes without resending accepted outputs (cached AND rerun)
        class _FakeRunTwoOutputs:
            async def events(self):
                yield SimpleNamespace(type="output.ready", payload=SimpleNamespace(target_umo="qq:FriendMessage:1", source="tool", content="msg-1"))
                yield SimpleNamespace(type="output.ready", payload=SimpleNamespace(target_umo="qq:FriendMessage:1", source="tool", content="msg-2"))

            async def result(self):
                return SimpleNamespace(status=_Status.COMPLETED, error=None, reason="completed")

        sent_partial: list = []
        fail_second = {"should_fail": True}

        async def _flaky_send(umo, chain):
            if chain == "CHAIN:msg-2" and fail_second["should_fail"]:
                fail_second["should_fail"] = False
                return False
            sent_partial.append(chain)
            return True

        ctx.agent.run_turn = AsyncMock(side_effect=lambda **kw: _FakeRunTwoOutputs())
        ctx.send_message = AsyncMock(side_effect=_flaky_send)
        with pytest.raises(RuntimeError, match="未投递"):
            await plugin._relay_report(task, report, "result", "key-partial-cached")
        assert sent_partial == ["CHAIN:msg-1"]
        assert db.execute("SELECT 1 FROM receipts WHERE id = ?", ("key-partial-cached",)).fetchone() is None

        # Same-process retry reuses cached outputs and skips msg-1 without rerunning run_turn
        assert await plugin._relay_report(task, report, "result", "key-partial-cached") is True
        assert sent_partial == ["CHAIN:msg-1", "CHAIN:msg-2"]
        assert ctx.agent.run_turn.await_count == 1
        assert db.execute("SELECT 1 FROM receipts WHERE id = ?", ("key-partial-cached",)).fetchone() is not None

        # Simulated process restart (memory cache cleared) loads the persisted relay batch from
        # SQLite instead of rerunning the model (so a reworded retry can never duplicate msg-1).
        class _FakeRunRewordedOutputs:
            async def events(self):
                yield SimpleNamespace(type="output.ready", payload=SimpleNamespace(target_umo="qq:FriendMessage:1", source="tool", content="msg-1-reworded"))
                yield SimpleNamespace(type="output.ready", payload=SimpleNamespace(target_umo="qq:FriendMessage:1", source="tool", content="msg-2-reworded"))

            async def result(self):
                return SimpleNamespace(status=_Status.COMPLETED, error=None, reason="completed")

        sent_rerun: list = []
        fail_rerun = {"should_fail": True}

        async def _flaky_send_rerun(umo, chain):
            if chain == "CHAIN:msg-2" and fail_rerun["should_fail"]:
                fail_rerun["should_fail"] = False
                return False
            sent_rerun.append(chain)
            return True

        run_seq = iter([_FakeRunTwoOutputs(), _FakeRunRewordedOutputs()])
        ctx.agent.run_turn = AsyncMock(side_effect=lambda **kw: next(run_seq))
        ctx.send_message = AsyncMock(side_effect=_flaky_send_rerun)
        with pytest.raises(RuntimeError, match="未投递"):
            await plugin._relay_report(task, report, "result", "key-partial-rerun")
        assert sent_rerun == ["CHAIN:msg-1"]
        assert (
            db.execute("SELECT 1 FROM relay_batches WHERE key = ?", ("key-partial-rerun",)).fetchone()
            is not None
        )
        plugin._pending_relay_cache().clear()  # Simulate process restart losing memory cache
        assert await plugin._relay_report(task, report, "result", "key-partial-rerun") is True
        assert sent_rerun == ["CHAIN:msg-1", "CHAIN:msg-2"]
        assert ctx.agent.run_turn.await_count == 1
        assert db.execute("SELECT 1 FROM receipts WHERE id = ?", ("key-partial-rerun",)).fetchone() is not None
        assert (
            db.execute("SELECT 1 FROM relay_batches WHERE key = ?", ("key-partial-rerun",)).fetchone()
            is None
        )

        # (f2) Host-skipped relay (reason="skipped") is intentional non-delivery, not retried as failure
        class _FakeRunSkipped:
            async def events(self):
                if False:
                    yield None

            async def result(self):
                return SimpleNamespace(status=_Status.COMPLETED, error=None, reason="skipped")

        ctx.agent.run_turn = AsyncMock(return_value=_FakeRunSkipped())
        assert await plugin._relay_report(task, report, "result", "key-host-skipped") is False
        assert db.execute("SELECT 1 FROM receipts WHERE id = ?", ("key-host-skipped",)).fetchone() is not None

        # (f3) Receipt-write failure after platform acceptance does not resend on same-process retry
        sent_db_fail: list = []
        orig_record_output = plugin._record_output_receipt
        db_fail_once = {"boom": True}

        def _flaky_record_output(sha_receipt):
            if db_fail_once["boom"]:
                db_fail_once["boom"] = False
                raise RuntimeError("sqlite busy")
            return orig_record_output(sha_receipt)

        ctx.agent.run_turn = AsyncMock(return_value=_FakeRunTwoOutputs())
        ctx.send_message = AsyncMock(side_effect=lambda umo, chain: sent_db_fail.append(chain) or True)
        plugin._record_output_receipt = _flaky_record_output
        try:
            with pytest.raises(RuntimeError, match="sqlite busy"):
                await plugin._relay_report(task, report, "result", "key-receipt-db-fail")
            assert sent_db_fail == ["CHAIN:msg-1"]
            assert await plugin._relay_report(task, report, "result", "key-receipt-db-fail") is True
            assert sent_db_fail == ["CHAIN:msg-1", "CHAIN:msg-2"]
        finally:
            plugin._record_output_receipt = orig_record_output

        # (g) Reset invalidating epoch during conversation lookup (same cid) or mid-delivery blocks send
        active_epochs = {1}
        chat_lock = asyncio.Lock()
        plugin.registry = SimpleNamespace(
            epoch_active=lambda umo, ep: ep in active_epochs,
            chats=SimpleNamespace(lock=lambda umo: chat_lock),
        )
        sent_mid: list = []

        async def _send_and_invalidate(umo, chain):
            sent_mid.append(chain)
            active_epochs.clear()  # Simulate /new or /reset during first send
            return True

        ctx.agent.run_turn = AsyncMock(return_value=_FakeRunTwoOutputs())
        ctx.send_message = AsyncMock(side_effect=_send_and_invalidate)
        assert await plugin._relay_report(task, report, "result", "key-mid") is True
        assert sent_mid == ["CHAIN:msg-1"]
        assert db.execute("SELECT 1 FROM receipts WHERE id = ?", ("key-mid",)).fetchone() is not None

        # Reset happens while get_curr_conversation_id awaits (cid preserved, epoch invalidated)
        active_epochs.add(1)
        sent_after_reset: list = []
        lookup_calls = {"count": 0}

        async def _cid_with_reset_during_delivery(_umo):
            lookup_calls["count"] += 1
            if lookup_calls["count"] == 3:
                # 1=pre-turn check, 2=post-turn check, 3=delivery-path check
                active_epochs.clear()
            return "cid-1"

        ctx.conversation_manager.get_curr_conversation_id = AsyncMock(side_effect=_cid_with_reset_during_delivery)
        ctx.agent.run_turn = AsyncMock(return_value=_FakeRunTwoOutputs())
        ctx.send_message = AsyncMock(side_effect=lambda umo, chain: sent_after_reset.append(chain) or True)
        assert await plugin._relay_report(task, report, "result", "key-reset-race") is False
        assert sent_after_reset == []
        assert db.execute("SELECT 1 FROM receipts WHERE id = ?", ("key-reset-race",)).fetchone() is not None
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
        plugin.maid_mode_config = MaidModeConfig(hide_native_tools=False)
        req_tools = compat.ToolSet(
            [
                compat.FunctionTool(name="maid_agent", description="", parameters={}),
                compat.FunctionTool(name="maid_report", description="", parameters={}),
                compat.FunctionTool(name="web_search", description="", parameters={}),
                compat.FunctionTool(name="send_message_to_user", description="", parameters={}),
            ]
        )
        req = SimpleNamespace(
            contexts=[],
            extra_user_content_parts=[],
            func_tool=req_tools,
            system_prompt="base-persona",
        )

        await plugin._on_main_llm_request(event, req)
        assert stopped["value"] is False
        assert req.contexts == [{"role": "assistant", "content": "[管家任务通知] ok"}]
        assert len(req.extra_user_content_parts) == 1
        # Keep req.func_tool intact (same policy as normal turns) instead of replacing with [send_tool]
        assert req.func_tool is req_tools
        assert [t.name for t in req.func_tool.tools] == [
            "maid_agent",
            "web_search",
            "send_message_to_user",
        ]
        assert req.system_prompt == "base-persona"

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


@pytest.mark.asyncio
async def test_preset_select_rejects_unstartable_workers_without_default_fallback(tmp_path):
    """preset_select validates the exact worker without default fallback and rechecks session after await."""
    db = Database(tmp_path / "preset_validate.sqlite")
    store = SessionStore(tmp_path, db)
    mux = SimpleNamespace(publish=Mock())
    host = SimpleNamespace(publish=Mock())
    try:
        valid_butler = _FakeStoredConfig(
            config_id=str(uuid4()),
            name="butler",
            config={"persona": {"tools": []}},
        )
        valid_research = _FakeStoredConfig(
            config_id=str(uuid4()),
            name="research",
            config={"persona": {"tools": []}},
        )
        migrated_broken = _FakeStoredConfig(
            config_id=str(uuid5(NAMESPACE_URL, "astrbot:agent-config:migrated_maid")),
            name="migrated_maid",
            config={"persona": {"persona_id": ""}},
        )
        missing_persona = _FakeStoredConfig(
            config_id=str(uuid4()),
            name="ghost_maid",
            config={"persona": {"persona_id": "nonexistent_persona"}},
        )
        cfg_store = _FakeAgentConfigStore(
            [valid_butler, valid_research, migrated_broken, missing_persona]
        )
        ctx = _v430_context(cfg_store, personas={})
        registry = DriverRegistry(
            ctx,
            store,
            mux,
            host,
            MaidModeConfig(
                default_agent_name="butler",
                allowed_agent_names=["butler", "research", "migrated_maid", "ghost_maid"],
            ),
        )
        api = ApiProxy(store=store, registry=registry, config_holder=SimpleNamespace())

        log = store.create_session(meta={"umo": "u:1", "agentName": "butler"})
        driver = registry.attach(log.session_id)
        driver.agent_name = "butler"

        # (1) Migrated worker without inline tools or linked persona is rejected before saving.
        with pytest.raises(RpcError) as migrated_exc:
            await api.preset_select({"sessionId": log.session_id, "agentPreset": "migrated_maid"})
        assert migrated_exc.value.code == "agent-preset-invalid"
        assert "没有可验证的工具配置" in migrated_exc.value.message
        assert log.load_meta()["agentName"] == "butler"
        assert driver.agent_name == "butler"

        # (2) Worker referencing a deleted persona is rejected before saving.
        with pytest.raises(RpcError) as ghost_exc:
            await api.preset_select({"sessionId": log.session_id, "agentPreset": "ghost_maid"})
        assert ghost_exc.value.code == "agent-preset-invalid"
        assert "人格不存在" in ghost_exc.value.message
        assert log.load_meta()["agentName"] == "butler"
        assert driver.agent_name == "butler"

        # (3) Worker disappearing between list and validation must NOT silently fall back to default "butler"
        #     and must NOT return a stale `available` list still naming the vanished preset.
        list_calls = {"n": 0}

        async def _vanishing_list():
            list_calls["n"] += 1
            if list_calls["n"] == 1:
                return [valid_butler, valid_research]
            return [valid_butler]

        cfg_store.list = _vanishing_list
        with pytest.raises(RpcError) as vanish_exc:
            await api.preset_select({"sessionId": log.session_id, "agentPreset": "research"})
        assert vanish_exc.value.code == "agent-preset-not-found"
        assert "available" not in vanish_exc.value.details
        assert log.load_meta()["agentName"] == "butler"

        # (4) Concurrent turn/start during the second (validation) store.list() await still rejects as locked.
        val_entered = asyncio.Event()
        val_release = asyncio.Event()
        race_calls = {"n": 0}

        async def _pause_on_validation_list():
            race_calls["n"] += 1
            if race_calls["n"] == 2:
                val_entered.set()
                await val_release.wait()
            return [valid_butler, valid_research]

        cfg_store.list = _pause_on_validation_list
        log_race = store.create_session(meta={"umo": "u:2", "agentName": "butler"})
        select_task = asyncio.create_task(
            api.preset_select({"sessionId": log_race.session_id, "agentPreset": "research"})
        )
        try:
            await asyncio.wait_for(val_entered.wait(), timeout=2.0)
            log_race.append("turn/start", {"turn": 1})
            val_release.set()
            with pytest.raises(RpcError) as race_exc:
                await select_task
            assert race_exc.value.code == "agent-preset-locked"
            assert log_race.load_meta()["agentName"] == "butler"
        finally:
            val_release.set()
            if not select_task.done():
                select_task.cancel()
                await asyncio.gather(select_task, return_exceptions=True)

        # (5) Valid preset remains selectable and updates meta/header/driver.
        cfg_store.list = AsyncMock(return_value=[valid_butler, valid_research])
        selected = await api.preset_select({"sessionId": log.session_id, "agentPreset": "research"})
        assert selected == {"agentPreset": "research"}
        assert log.load_meta()["agentName"] == "research"
        assert (log.load_header() or {}).get("agentPreset") == "research"
        assert driver.agent_name == "research"
    finally:
        db.close()


@pytest.mark.asyncio
async def test_relay_v430_startup_timeout_shared_deadline_and_cancellation(tmp_path, monkeypatch):
    """Relay deadline starts before run_turn(), covers startup+collection, and handles cancel without handle."""

    class _Status:
        COMPLETED = "completed"
        FAILED = "failed"
        CANCELLED = "cancelled"

    monkeypatch.setattr(
        "astrbot_plugin_maid_agent.main.resolve_agent_turn_api",
        lambda: (lambda text: {"plain": text}, _Status, lambda content: f"CHAIN:{content}"),
    )
    task = {"taskId": "t-start", "umo": "qq:FriendMessage:10", "conversationId": "cid-10", "epoch": 1, "description": "启动超时"}
    report = {"state": "ready", "summary": "done"}

    # (a) Stalled run_turn() (no handle returned) times out within deadline and cancels startup.
    startup_cancelled = {"value": False}

    async def _stalled_run_turn(**_kw):
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            startup_cancelled["value"] = True
            raise

    ctx = SimpleNamespace(
        conversation_manager=SimpleNamespace(get_curr_conversation_id=AsyncMock(return_value="cid-10")),
        agent=SimpleNamespace(run_turn=AsyncMock(side_effect=_stalled_run_turn)),
        send_message=AsyncMock(return_value=True),
    )
    plugin, db = _make_relay_plugin(tmp_path, ctx)
    plugin._relay_turn_timeout_s = 0.06
    plugin._relay_cancel_timeout_s = 0.05
    try:
        t0 = asyncio.get_running_loop().time()
        with pytest.raises(TimeoutError, match="超时"):
            await _await_relay_with_watchdog(
                plugin._relay_report(task, report, "result", "key-startup-timeout")
            )
        elapsed = asyncio.get_running_loop().time() - t0
        assert elapsed < 1.0
        assert startup_cancelled["value"] is True
        assert db.execute("SELECT 1 FROM receipts WHERE id = ?", ("key-startup-timeout",)).fetchone() is None

        # (b) Shared deadline with controlled clock: lookup + startup + collection share ONE 80ms
        #     budget (distinguishing remaining 30ms collection budget from a fresh 80ms timeout).
        collect_cancelled = {"value": False}
        fake_now = [100.0]
        monkeypatch.setattr("astrbot_plugin_maid_agent.main._relay_monotonic", lambda: fake_now[0])

        real_wait_for = asyncio.wait_for
        real_wait = asyncio.wait
        lookup_timeouts: list[float | None] = []
        wait_timeouts: list[tuple[str, float | None]] = []

        async def _spy_wait_for(aw, timeout=None):
            lookup_timeouts.append(timeout)
            return await real_wait_for(aw, timeout=timeout)

        async def _spy_wait(fs, *, timeout=None, return_when=asyncio.ALL_COMPLETED):
            names = sorted(t.get_name() for t in fs if isinstance(t, asyncio.Task))
            label = names[0] if names else "unknown"
            wait_timeouts.append((label, timeout))
            return await real_wait(fs, timeout=timeout, return_when=return_when)

        monkeypatch.setattr("astrbot_plugin_maid_agent.main.asyncio.wait_for", _spy_wait_for)
        monkeypatch.setattr("astrbot_plugin_maid_agent.main.asyncio.wait", _spy_wait)

        class _SlowCollectRun:
            async def events(self):
                await asyncio.sleep(5.0)
                yield  # pragma: no cover

            async def result(self):
                return SimpleNamespace(status=_Status.COMPLETED, error=None, reason="completed")

            async def cancel(self):
                collect_cancelled["value"] = True

        async def _lookup_20ms(_umo):
            fake_now[0] += 0.02
            return "cid-10"

        async def _startup_30ms(**_kw):
            fake_now[0] += 0.03
            return _SlowCollectRun()

        plugin._relay_turn_timeout_s = 0.08
        ctx.conversation_manager.get_curr_conversation_id = AsyncMock(side_effect=_lookup_20ms)
        ctx.agent.run_turn = AsyncMock(side_effect=_startup_30ms)
        with pytest.raises(TimeoutError, match="超时"):
            await _await_relay_with_watchdog(
                plugin._relay_report(task, report, "result", "key-shared-deadline")
            )
        assert collect_cancelled["value"] is True
        assert len(lookup_timeouts) == 1
        assert lookup_timeouts[0] == pytest.approx(0.08)
        start_budgets = [t for name, t in wait_timeouts if "maid-relay-start-" in name]
        collect_budgets = [t for name, t in wait_timeouts if "maid-relay-collect-" in name]
        assert len(start_budgets) == 1 and start_budgets[0] == pytest.approx(0.06)
        assert len(collect_budgets) == 1 and collect_budgets[0] == pytest.approx(0.03)

        # (b2) Stalled first get_curr_conversation_id() (e.g. held selection lock) times out under
        #      the shared deadline before run_turn() is ever called.
        monkeypatch.undo()
        monkeypatch.setattr(
            "astrbot_plugin_maid_agent.main.resolve_agent_turn_api",
            lambda: (lambda text: {"plain": text}, _Status, lambda content: f"CHAIN:{content}"),
        )
        lookup_cancelled = {"value": False}

        async def _stalled_lookup(_umo):
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                lookup_cancelled["value"] = True
                raise

        plugin._relay_turn_timeout_s = 0.05
        ctx.conversation_manager.get_curr_conversation_id = AsyncMock(side_effect=_stalled_lookup)
        ctx.agent.run_turn = AsyncMock(side_effect=AssertionError("must not start run_turn when lookup stalls"))
        with pytest.raises(TimeoutError, match="超时"):
            await _await_relay_with_watchdog(
                plugin._relay_report(task, report, "result", "key-lookup-timeout")
            )
        assert lookup_cancelled["value"] is True
        ctx.agent.run_turn.assert_not_called()
        assert db.execute("SELECT 1 FROM receipts WHERE id = ?", ("key-lookup-timeout",)).fetchone() is None

        # Restore normal conversation lookup for (c).
        ctx.conversation_manager.get_curr_conversation_id = AsyncMock(return_value="cid-10")

        # (c) Caller cancellation while awaiting run_turn() cancels startup cleanly without a handle.
        entered_start = asyncio.Event()
        cancel_seen = {"value": False}

        async def _blocking_start(**_kw):
            entered_start.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancel_seen["value"] = True
                raise

        plugin._relay_turn_timeout_s = 10.0
        ctx.agent.run_turn = AsyncMock(side_effect=_blocking_start)
        relay_task = asyncio.create_task(
            plugin._relay_report(task, report, "result", "key-startup-cancel")
        )
        await asyncio.wait_for(entered_start.wait(), timeout=2.0)
        relay_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(relay_task, timeout=1.0)
        assert cancel_seen["value"] is True
    finally:
        db.close()


@pytest.mark.asyncio
async def test_relay_v430_bounded_cancel_cleanup_prevents_overlap_and_shutdown_hang(tmp_path, monkeypatch):
    """Hung run.cancel() is bounded on timeout and shutdown, and blocks overlapping retries until settled."""

    class _Status:
        COMPLETED = "completed"
        FAILED = "failed"
        CANCELLED = "cancelled"

    monkeypatch.setattr(
        "astrbot_plugin_maid_agent.main.resolve_agent_turn_api",
        lambda: (lambda text: {"plain": text}, _Status, lambda content: f"CHAIN:{content}"),
    )
    task = {"taskId": "t-cancel", "umo": "qq:FriendMessage:11", "conversationId": "cid-11", "epoch": 1, "description": "取消超时"}
    report = {"state": "ready", "summary": "done"}

    cancel_started = asyncio.Event()
    release_cancel = asyncio.Event()
    shutdown_release = asyncio.Event()
    relay_task: asyncio.Task | None = None

    class _HungCancelRun:
        async def events(self):
            await asyncio.Event().wait()
            yield  # pragma: no cover

        async def result(self):
            return SimpleNamespace(status=_Status.COMPLETED, error=None, reason="completed")

        async def cancel(self):
            cancel_started.set()
            await release_cancel.wait()

    class _QuickSuccessRun:
        async def events(self):
            yield SimpleNamespace(
                type="output.ready",
                payload=SimpleNamespace(target_umo="qq:FriendMessage:11", source="reply", content="recovered"),
            )

        async def result(self):
            return SimpleNamespace(status=_Status.COMPLETED, error=None, reason="completed")

    sent: list = []
    runs = iter([_HungCancelRun(), _QuickSuccessRun()])
    ctx = SimpleNamespace(
        conversation_manager=SimpleNamespace(get_curr_conversation_id=AsyncMock(return_value="cid-11")),
        agent=SimpleNamespace(run_turn=AsyncMock(side_effect=lambda **_kw: next(runs))),
        send_message=AsyncMock(side_effect=lambda umo, chain: sent.append((umo, chain)) or True),
    )
    plugin, db = _make_relay_plugin(tmp_path, ctx)
    plugin._relay_turn_timeout_s = 0.05
    plugin._relay_cancel_timeout_s = 0.04
    try:
        # (1) Timeout bounds run.cancel() instead of hanging forever, and retains unsettled cleanup ownership.
        t0 = asyncio.get_running_loop().time()
        with pytest.raises(TimeoutError, match="超时"):
            await plugin._relay_report(task, report, "result", "key-hung-cancel")
        assert asyncio.get_running_loop().time() - t0 < 1.0
        assert cancel_started.is_set()
        assert ctx.agent.run_turn.await_count == 1
        assert "key-hung-cancel" in plugin._relay_cleanup_tasks()

        # (2) Retry while cleanup is still unsettled must NOT start an overlapping run_turn().
        with pytest.raises(TimeoutError, match="尚未完成"):
            await plugin._relay_report(task, report, "result", "key-hung-cancel")
        assert ctx.agent.run_turn.await_count == 1

        # (3) Once the hung cleanup settles, the next retry starts cleanly and delivers.
        release_cancel.set()
        await asyncio.sleep(0.02)
        assert await plugin._relay_report(task, report, "result", "key-hung-cancel") is True
        assert ctx.agent.run_turn.await_count == 2
        assert sent == [("qq:FriendMessage:11", "CHAIN:recovered")]

        # (4) Shutdown cancellation also bounds hung run.cancel() so caller/EffectQueue.stop() finishes promptly.
        shutdown_cancel_started = asyncio.Event()
        collect_entered = asyncio.Event()

        class _ShutdownHungCancelRun:
            async def events(self):
                collect_entered.set()
                await asyncio.Event().wait()
                yield  # pragma: no cover

            async def result(self):
                return SimpleNamespace(status=_Status.COMPLETED, error=None, reason="completed")

            async def cancel(self):
                shutdown_cancel_started.set()
                await shutdown_release.wait()

        plugin._relay_turn_timeout_s = 10.0
        plugin._relay_cancel_timeout_s = 0.04
        ctx.agent.run_turn = AsyncMock(return_value=_ShutdownHungCancelRun())
        relay_task = asyncio.create_task(
            plugin._relay_report(task, report, "result", "key-shutdown-hung")
        )
        await asyncio.wait_for(collect_entered.wait(), timeout=2.0)
        t_stop = asyncio.get_running_loop().time()
        relay_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(relay_task, timeout=1.0)
        assert asyncio.get_running_loop().time() - t_stop < 1.0
        assert shutdown_cancel_started.is_set()
        assert "key-shutdown-hung" in plugin._relay_cleanup_tasks()
        shutdown_release.set()
        await asyncio.sleep(0.02)
    finally:
        release_cancel.set()
        shutdown_release.set()
        if relay_task is not None and not relay_task.done():
            relay_task.cancel()
            await asyncio.gather(relay_task, return_exceptions=True)
        pending_cleanups = [
            cleanup_task
            for _, cleanup_task in list(plugin._relay_cleanup_tasks().values())
            if not cleanup_task.done()
        ]
        if pending_cleanups:
            await asyncio.gather(*pending_cleanups, return_exceptions=True)
        db.close()


@pytest.mark.asyncio
async def test_relay_v430_persisted_output_components_roundtrip_and_v1_db_upgrade(tmp_path):
    """Persisted relay batches round-trip real 4.30 OutputComponent tuples across DB reopen and v1 DBs."""
    try:
        from astrbot.core.agent.output import ImageOutput, PathMedia, PlainOutput
        from astrbot.core.agent_output_content import chain_from_content
    except ModuleNotFoundError as exc:
        if compat._is_missing_module_error(exc, "astrbot.core.agent.output"):
            pytest.skip("AstrBot <=4.29 无 OutputComponent 模型")
        raise

    # Create a legacy schema-v1 SQLite DB without relay_batches and verify Database upgrades it in place.
    import sqlite3

    db_path = tmp_path / "legacy_v1.sqlite"
    raw_conn = sqlite3.connect(db_path)
    raw_conn.executescript(
        "BEGIN;"
        "CREATE TABLE sessions (id TEXT PRIMARY KEY, header TEXT NOT NULL, meta TEXT NOT NULL);"
        "CREATE TABLE receipts (id TEXT PRIMARY KEY, at INTEGER NOT NULL);"
        "PRAGMA user_version = 1;"
        "COMMIT;"
    )
    raw_conn.close()

    _, turn_status, _ = compat.resolve_agent_turn_api()
    task = {"taskId": "t-rt", "umo": "qq:FriendMessage:12", "conversationId": "cid-12", "epoch": 1, "description": "持久化"}
    report = {"state": "ready", "summary": "ok"}

    part_a = (PlainOutput(text="第一条更新"),)
    part_b = (
        PlainOutput(text="第二条附带图片"),
        ImageOutput(source=PathMedia(path="/tmp/demo.png")),
    )

    class _RealComponentsRun:
        async def events(self):
            yield SimpleNamespace(
                type="output.ready",
                payload=SimpleNamespace(target_umo="qq:FriendMessage:12", source="tool", content=part_a),
            )
            yield SimpleNamespace(
                type="output.ready",
                payload=SimpleNamespace(target_umo="qq:FriendMessage:12", source="tool", content=part_b),
            )

        async def result(self):
            return SimpleNamespace(status=turn_status.COMPLETED, error=None, reason="completed")

    sent_chains: list = []

    async def _fail_second_send(_umo, chain):
        if len(chain.chain) > 1:
            return False
        sent_chains.append(chain)
        return True

    db1 = Database(db_path)
    try:
        ctx1 = SimpleNamespace(
            conversation_manager=SimpleNamespace(get_curr_conversation_id=AsyncMock(return_value="cid-12")),
            agent=SimpleNamespace(run_turn=AsyncMock(return_value=_RealComponentsRun())),
            send_message=AsyncMock(side_effect=_fail_second_send),
        )
        plugin1 = object.__new__(MaidAgent)
        plugin1.db = db1
        plugin1.context = ctx1
        plugin1.maid_mode_config = MaidModeConfig()
        plugin1.registry = SimpleNamespace(epoch_active=lambda _umo, ep: ep == 1)

        with pytest.raises(RuntimeError, match="未投递"):
            await plugin1._relay_report(task, report, "result", "key-real-rt")
        assert len(sent_chains) == 1
        assert sent_chains[0].get_plain_text() == "第一条更新"
    finally:
        db1.close()

    # Full simulated process restart: fresh Database + fresh MaidAgent instance; run_turn must NOT run again.
    db2 = Database(db_path)
    try:
        ctx2 = SimpleNamespace(
            conversation_manager=SimpleNamespace(get_curr_conversation_id=AsyncMock(return_value="cid-12")),
            agent=SimpleNamespace(
                run_turn=AsyncMock(side_effect=AssertionError("persisted batch must avoid rerunning model"))
            ),
            send_message=AsyncMock(side_effect=lambda _umo, chain: sent_chains.append(chain) or True),
        )
        plugin2 = object.__new__(MaidAgent)
        plugin2.db = db2
        plugin2.context = ctx2
        plugin2.maid_mode_config = MaidModeConfig()
        plugin2.registry = SimpleNamespace(epoch_active=lambda _umo, ep: ep == 1)

        assert await plugin2._relay_report(task, report, "result", "key-real-rt") is True
        ctx2.agent.run_turn.assert_not_called()
        assert len(sent_chains) == 2
        expected_chain = chain_from_content(part_b)
        assert len(sent_chains[1].chain) == len(expected_chain.chain) == 2
        assert sent_chains[1].get_plain_text() == "第二条附带图片"
        assert type(sent_chains[1].chain[1]) is type(expected_chain.chain[1])
        assert getattr(sent_chains[1].chain[1], "file", None) == getattr(
            expected_chain.chain[1], "file", None
        )
        assert getattr(sent_chains[1].chain[1], "file", None) == "/tmp/demo.png"
        assert db2.execute("SELECT 1 FROM receipts WHERE id = ?", ("key-real-rt",)).fetchone() is not None
        assert db2.execute("SELECT 1 FROM relay_batches WHERE key = ?", ("key-real-rt",)).fetchone() is None
    finally:
        db2.close()


@pytest.mark.asyncio
async def test_session_create_validates_worker_persona_and_preset_select_rechecks_allowlist(tmp_path):
    """session_create runs exact no-fallback worker validation; both RPCs close allowlist TOCTOU."""
    db = Database(tmp_path / "session_create_validate.sqlite")
    store = SessionStore(tmp_path, db)
    mux = SimpleNamespace(publish=Mock())
    host = SimpleNamespace(publish=Mock())
    try:
        valid_butler = _FakeStoredConfig(
            config_id=str(uuid4()),
            name="butler",
            config={"persona": {"tools": []}},
        )
        valid_research = _FakeStoredConfig(
            config_id=str(uuid4()),
            name="research",
            config={"persona": {"tools": []}},
        )
        missing_persona = _FakeStoredConfig(
            config_id=str(uuid4()),
            name="ghost_maid",
            config={"persona": {"persona_id": "deleted_persona"}},
        )
        migrated_broken = _FakeStoredConfig(
            config_id=str(uuid5(NAMESPACE_URL, "astrbot:agent-config:migrated_maid")),
            name="migrated_maid",
            config={"persona": {"persona_id": ""}},
        )
        cfg_store = _FakeAgentConfigStore(
            [valid_butler, valid_research, missing_persona, migrated_broken]
        )
        ctx = _v430_context(cfg_store, personas={})
        registry = DriverRegistry(
            ctx,
            store,
            mux,
            host,
            MaidModeConfig(
                default_agent_name="butler",
                allowed_agent_names=["butler", "research", "ghost_maid", "migrated_maid", "vanished"],
            ),
        )
        api = ApiProxy(store=store, registry=registry, config_holder=SimpleNamespace())

        # (1) session_create rejects missing-persona worker before creating any session.
        with pytest.raises(RpcError) as ghost_exc:
            await api.session_create({"agentPreset": "ghost_maid"})
        assert ghost_exc.value.code == "agent-preset-invalid"
        assert "人格不存在" in ghost_exc.value.message
        assert store.list_session_ids() == []

        # (2) session_create rejects migrated worker with no persona/tools.
        with pytest.raises(RpcError) as migrated_exc:
            await api.session_create({"agentPreset": "migrated_maid"})
        assert migrated_exc.value.code == "agent-preset-invalid"
        assert store.list_session_ids() == []

        # (3) session_create rejects missing worker without silently falling back to default_agent_name.
        with pytest.raises(RpcError) as missing_exc:
            await api.session_create({"agentPreset": "vanished"})
        assert missing_exc.value.code == "agent-preset-not-found"
        assert store.list_session_ids() == []

        # (4) Valid preset creates session normally.
        created = await api.session_create({"agentPreset": "butler"})
        assert created["agentPreset"] == "butler"
        sid = created["sessionId"]
        assert store.exists(sid)

        # (5) preset_select TOCTOU: removing preset from allowed_agent_names while resolve_worker awaits rejects save.
        val_entered = asyncio.Event()
        val_release = asyncio.Event()
        calls = {"n": 0}

        async def _paused_list():
            calls["n"] += 1
            if calls["n"] == 2:
                val_entered.set()
                await val_release.wait()
            return [valid_butler, valid_research]

        cfg_store.list = _paused_list
        select_task = asyncio.create_task(
            api.preset_select({"sessionId": sid, "agentPreset": "research"})
        )
        try:
            await asyncio.wait_for(val_entered.wait(), timeout=2.0)
            registry.config = MaidModeConfig(
                default_agent_name="butler",
                allowed_agent_names=["butler"],
            )
            val_release.set()
            with pytest.raises(RpcError) as toctou_exc:
                await select_task
            assert toctou_exc.value.code == "agent-preset-not-allowed"
            assert store.log(sid).load_meta()["agentName"] == "butler"
            assert (store.log(sid).load_header() or {}).get("agentPreset") == "butler"
            assert registry.driver(sid).agent_name == "butler"
        finally:
            val_release.set()
            if not select_task.done():
                select_task.cancel()
                await asyncio.gather(select_task, return_exceptions=True)

        # (6) session_create TOCTOU: removing preset from allowlist during resolve_worker rejects creation.
        create_entered = asyncio.Event()
        create_release = asyncio.Event()

        async def _paused_create_list():
            create_entered.set()
            await create_release.wait()
            return [valid_butler, valid_research]

        cfg_store.list = _paused_create_list
        registry.config = MaidModeConfig(
            default_agent_name="butler",
            allowed_agent_names=["butler", "research"],
        )
        create_task = asyncio.create_task(api.session_create({"agentPreset": "research"}))
        try:
            await asyncio.wait_for(create_entered.wait(), timeout=2.0)
            registry.config = MaidModeConfig(
                default_agent_name="butler",
                allowed_agent_names=["butler"],
            )
            create_release.set()
            with pytest.raises(RpcError) as create_toctou_exc:
                await create_task
            assert create_toctou_exc.value.code == "agent-preset-not-allowed"
            assert store.list_session_ids() == [sid]
        finally:
            create_release.set()
            if not create_task.done():
                create_task.cancel()
                await asyncio.gather(create_task, return_exceptions=True)
    finally:
        db.close()


def test_database_init_ddl_failure_releases_connection_and_lock(tmp_path, monkeypatch):
    """If Database.__init__ DDL fails (e.g. disk full), both connection and .lock are closed before re-raising."""
    import sqlite3

    db_path = tmp_path / "ddl_fail.sqlite"
    raw = sqlite3.connect(db_path)
    raw.executescript(
        "BEGIN;"
        "CREATE TABLE sessions (id TEXT PRIMARY KEY, header TEXT NOT NULL, meta TEXT NOT NULL);"
        "CREATE TABLE receipts (id TEXT PRIMARY KEY, at INTEGER NOT NULL);"
        "PRAGMA user_version = 1;"
        "COMMIT;"
    )
    raw.close()

    real_connect = sqlite3.connect

    class _FailingConnWrapper:
        def __init__(self, inner):
            self._inner = inner
            self.closed = False

        def execute(self, sql, *args, **kwargs):
            if "CREATE TABLE IF NOT EXISTS relay_batches" in sql:
                raise sqlite3.OperationalError("database or disk is full")
            return self._inner.execute(sql, *args, **kwargs)

        def executescript(self, sql):
            return self._inner.executescript(sql)

        def close(self):
            self.closed = True
            return self._inner.close()

    created_wrappers: list[_FailingConnWrapper] = []

    def _connect_with_ddl_failure(*args, **kwargs):
        wrapper = _FailingConnWrapper(real_connect(*args, **kwargs))
        created_wrappers.append(wrapper)
        return wrapper

    monkeypatch.setattr("astrbot_plugin_maid_agent.harness.db.sqlite3.connect", _connect_with_ddl_failure)

    # Keep caught exception alive so traceback retains the failed Database instance frame.
    caught: Exception | None = None
    try:
        Database(db_path)
    except sqlite3.OperationalError as exc:
        caught = exc

    assert caught is not None
    assert "disk is full" in str(caught)
    assert len(created_wrappers) == 1
    assert created_wrappers[0].closed is True

    # Restore normal sqlite3.connect and verify immediate retry acquires lock & upgrades cleanly.
    monkeypatch.undo()
    db_retry = Database(db_path)
    try:
        row = db_retry.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='relay_batches'"
        ).fetchone()
        assert row == ("relay_batches",)
    finally:
        db_retry.close()


@pytest.mark.asyncio
async def test_relay_v430_file_only_real_output_component_keeps_reply_text(tmp_path):
    """Real AstrBot 4.30 FileOutput tool output + PlainOutput reply delivers both without dropping text."""
    try:
        from astrbot.core.agent.output import FileOutput, PathMedia, PlainOutput
    except ModuleNotFoundError as exc:
        if compat._is_missing_module_error(exc, "astrbot.core.agent.output"):
            pytest.skip("AstrBot <=4.29 无 OutputComponent 模型")
        raise

    _, turn_status, _ = compat.resolve_agent_turn_api()
    task = {"taskId": "t-file", "umo": "qq:FriendMessage:13", "conversationId": "cid-13", "epoch": 1, "description": "生成文件"}
    report = {"state": "ready", "summary": "已生成"}

    class _FileOnlyToolPlusReplyRun:
        async def events(self):
            yield SimpleNamespace(
                type="output.ready",
                payload=SimpleNamespace(
                    target_umo="qq:FriendMessage:13",
                    source="tool",
                    content=(FileOutput(source=PathMedia(path="/tmp/report.pdf"), name="report.pdf"),),
                ),
            )
            yield SimpleNamespace(
                type="output.ready",
                payload=SimpleNamespace(
                    target_umo="qq:FriendMessage:13",
                    source="reply",
                    content=(PlainOutput(text="管家已经生成好报告，请问还需要补充其他数据吗？"),),
                ),
            )

        async def result(self):
            return SimpleNamespace(status=turn_status.COMPLETED, error=None, reason="completed")

    sent_chains: list = []
    ctx = SimpleNamespace(
        conversation_manager=SimpleNamespace(get_curr_conversation_id=AsyncMock(return_value="cid-13")),
        agent=SimpleNamespace(run_turn=AsyncMock(return_value=_FileOnlyToolPlusReplyRun())),
        send_message=AsyncMock(side_effect=lambda _umo, chain: sent_chains.append(chain) or True),
    )
    plugin, db = _make_relay_plugin(tmp_path, ctx)
    try:
        assert await plugin._relay_report(task, report, "question", "key-real-file-reply") is True
        assert len(sent_chains) == 2
        assert sent_chains[0].get_plain_text() == ""
        assert len(sent_chains[0].chain) == 1
        assert sent_chains[1].get_plain_text() == "管家已经生成好报告，请问还需要补充其他数据吗？"
    finally:
        db.close()


@pytest.mark.asyncio
async def test_api_session_models_preset_list_provider_validation_and_rpc_codes(tmp_path):
    """Cover session_models deletion/worker-switch races, preset_list errors/filtering, provider validation, and RPC codes."""
    assert "agent-preset-not-allowed" in RPC_ERROR_CODES

    db = Database(tmp_path / "api_hardening.sqlite")
    store = SessionStore(tmp_path, db)
    mux = SimpleNamespace(publish=Mock())
    host = SimpleNamespace(publish=Mock())
    try:
        provider_a = SimpleNamespace(meta=lambda: SimpleNamespace(id="prov-a", model="m-a", type="openai"))
        provider_b = SimpleNamespace(meta=lambda: SimpleNamespace(id="prov-b", model="m-b", type="openai"))
        live_providers = {"prov-a": provider_a, "prov-b": provider_b}

        worker_a = _FakeStoredConfig(
            config_id=str(uuid4()),
            name="worker_a",
            config={"model": {"provider_id": "prov-a"}, "persona": {"tools": []}},
        )
        worker_b = _FakeStoredConfig(
            config_id=str(uuid4()),
            name="worker_b",
            config={"model": {"provider_id": "prov-b"}, "persona": {"tools": []}},
        )
        worker_inherit = _FakeStoredConfig(
            config_id=str(uuid4()),
            name="worker_inherit",
            config={"persona": {"tools": []}},
        )
        worker_deleted_prov = _FakeStoredConfig(
            config_id=str(uuid4()),
            name="worker_dead_prov",
            config={"model": {"provider_id": "prov-deleted"}, "persona": {"tools": []}},
        )
        worker_deleted_persona = _FakeStoredConfig(
            config_id=str(uuid4()),
            name="worker_dead_persona",
            config={"persona": {"persona_id": "missing_persona"}},
        )
        worker_migrated_broken = _FakeStoredConfig(
            config_id=str(uuid5(NAMESPACE_URL, "astrbot:agent-config:migrated_broken")),
            name="migrated_broken",
            config={"persona": {"persona_id": ""}},
        )

        cfg_store = _FakeAgentConfigStore(
            [
                worker_a,
                worker_b,
                worker_inherit,
                worker_deleted_prov,
                worker_deleted_persona,
                worker_migrated_broken,
            ]
        )
        ctx = _v430_context(cfg_store, personas={})
        ctx.get_all_providers = lambda: list(live_providers.values())
        ctx.get_provider_by_id = lambda pid: live_providers.get(pid)
        ctx.get_current_chat_provider_id = AsyncMock(return_value="prov-a")

        registry = DriverRegistry(
            ctx,
            store,
            mux,
            host,
            MaidModeConfig(
                default_agent_name="worker_a",
                allowed_agent_names=[
                    "worker_a",
                    "worker_b",
                    "worker_inherit",
                    "worker_dead_prov",
                    "worker_dead_persona",
                    "migrated_broken",
                ],
            ),
        )
        api = ApiProxy(store=store, registry=registry, config_holder=SimpleNamespace())

        # (1) preset_list excludes workers with deleted persona or broken migration, keeping runnable ones.
        listed = await api.preset_list({})
        listed_ids = [p["id"] for p in listed["presets"]]
        assert "worker_dead_persona" not in listed_ids
        assert "migrated_broken" not in listed_ids
        assert {"worker_a", "worker_b", "worker_inherit"}.issubset(set(listed_ids))

        # (2) preset_list propagates native worker-store read failures as RPC internal error;
        #     empty store still returns an empty list.
        cfg_store.list = AsyncMock(side_effect=RuntimeError("sqlite locked"))
        with pytest.raises(RpcError) as store_err:
            await api.preset_list({})
        assert store_err.value.code == "internal"
        assert "sqlite locked" in store_err.value.message

        cfg_store.list = AsyncMock(return_value=[])
        empty_listed = await api.preset_list({})
        assert empty_listed["presets"] == []

        # Restore full store.
        cfg_store.list = AsyncMock(
            return_value=[
                worker_a,
                worker_b,
                worker_inherit,
                worker_deleted_prov,
                worker_deleted_persona,
                worker_migrated_broken,
            ]
        )

        # (3) session_create & preset_select reject worker with missing explicit provider when no valid override exists;
        #     inherited-provider worker succeeds; valid session override allows preset_select.
        with pytest.raises(RpcError) as dead_create:
            await api.session_create({"agentPreset": "worker_dead_prov"})
        assert dead_create.value.code == "agent-preset-invalid"
        assert "prov-deleted" in dead_create.value.message

        created_inherit = await api.session_create({"agentPreset": "worker_inherit"})
        assert created_inherit["agentPreset"] == "worker_inherit"

        log = store.create_session(meta={"umo": "u:1", "agentName": "worker_a"})
        with pytest.raises(RpcError) as dead_select:
            await api.preset_select({"sessionId": log.session_id, "agentPreset": "worker_dead_prov"})
        assert dead_select.value.code == "agent-preset-invalid"
        assert log.load_meta()["agentName"] == "worker_a"

        # With a valid session provider override, selecting worker_dead_prov is permitted.
        log.update_meta(providerId="prov-b")
        ok_override = await api.preset_select({"sessionId": log.session_id, "agentPreset": "worker_dead_prov"})
        assert ok_override == {"agentPreset": "worker_dead_prov"}
        log.update_meta(agentName="worker_a", providerId="")

        # (4) session_models returns session-not-found if session is deleted while awaiting resolve_worker.
        entered_del = asyncio.Event()
        release_del = asyncio.Event()
        orig_list = cfg_store.list

        async def _list_pause_for_delete():
            entered_del.set()
            await release_del.wait()
            return [worker_a, worker_b]

        cfg_store.list = _list_pause_for_delete
        log_del = store.create_session(meta={"umo": "u:del", "agentName": "worker_a"})
        models_del_task = asyncio.create_task(api.session_models({"sessionId": log_del.session_id}))
        try:
            await asyncio.wait_for(entered_del.wait(), timeout=2.0)
            store.delete_session(log_del.session_id)
            release_del.set()
            with pytest.raises(RpcError) as del_exc:
                await models_del_task
            assert del_exc.value.code == "session-not-found"
        finally:
            release_del.set()
            if not models_del_task.done():
                models_del_task.cancel()
                await asyncio.gather(models_del_task, return_exceptions=True)

        # (5) session_models re-resolves worker B if preset switches A -> B while awaiting worker A.
        entered_sw = asyncio.Event()
        release_sw = asyncio.Event()
        sw_calls = {"n": 0}

        async def _list_pause_first():
            sw_calls["n"] += 1
            if sw_calls["n"] == 1:
                entered_sw.set()
                await release_sw.wait()
            return [worker_a, worker_b]

        cfg_store.list = _list_pause_first
        log_sw = store.create_session(meta={"umo": "u:sw", "agentName": "worker_a"})
        driver_sw = registry.attach(log_sw.session_id)
        driver_sw.agent_name = "worker_a"
        models_sw_task = asyncio.create_task(api.session_models({"sessionId": log_sw.session_id}))
        try:
            await asyncio.wait_for(entered_sw.wait(), timeout=2.0)
            log_sw.update_meta(agentName="worker_b")
            driver_sw.agent_name = "worker_b"
            release_sw.set()
            models_sw = await models_sw_task
            assert models_sw["current"]["provider"] == "prov-b"
            assert models_sw["current"]["model"] == "m-b"
            assert models_sw["current"]["override"] is False
        finally:
            release_sw.set()
            if not models_sw_task.done():
                models_sw_task.cancel()
                await asyncio.gather(models_sw_task, return_exceptions=True)
            cfg_store.list = orig_list
    finally:
        db.close()


@pytest.mark.asyncio
async def test_chat_dispatch_translates_worker_store_failure_and_preserves_cancel(tmp_path):
    """Non-ValueError worker storage failures return a structured dispatch error while CancelledError propagates."""
    db = Database(tmp_path / "dispatch_err.sqlite")
    store = SessionStore(tmp_path, db)
    mux = SimpleNamespace(publish=Mock())
    host = SimpleNamespace(publish=Mock())
    try:
        cfg_store = _FakeAgentConfigStore([])
        cfg_store.list = AsyncMock(side_effect=RuntimeError("database busy"))
        ctx = _v430_context(cfg_store)
        ctx.conversation_manager = SimpleNamespace(get_curr_conversation_id=AsyncMock(return_value="cid-d"))
        cfg = MaidModeConfig(default_agent_name="butler", allowed_agent_names=["butler"])
        registry = DriverRegistry(ctx, store, mux, host, cfg)
        plugin = SimpleNamespace(
            context=ctx,
            maid_mode_config=cfg,
            registry=registry,
            store=store,
            _sync_config_from_store=lambda: None,
        )
        runtime = ChatRuntime(plugin)
        event = SimpleNamespace(
            unified_msg_origin="qq:FriendMessage:88",
            message_str="帮我查一下",
            get_extra=lambda _k, default=None: default,
            get_sender_id=lambda: "u88",
            get_sender_name=lambda: "Alice",
        )
        form = {
            "rule_assessments": [],
            "direction": {
                "implementation_requested": False,
                "target_basis": "specified",
                "requires_design_decision": False,
                "evidence": "帮我查一下",
            },
            "intent_evidence": "帮我查一下",
            "scope": "查资料",
        }
        outcome = await runtime.dispatch(event, prompt="查资料", form=form)
        assert outcome["status"] == "error"
        assert "database busy" in outcome["error"]
        assert "tasks" in outcome

        # Cancellation must propagate rather than being converted into a dispatch error.
        cfg_store.list = AsyncMock(side_effect=asyncio.CancelledError())
        with pytest.raises(asyncio.CancelledError):
            await runtime.dispatch(event, prompt="查资料", form=form)
    finally:
        db.close()


@pytest.mark.asyncio
async def test_wake_main_agent_restores_delivery_status_on_retry_and_stale_partial_delivery(tmp_path, monkeypatch):
    """Retry after failed emit_delivery repairs status to sent/skipped without resending; stale partial retry keeps sent."""

    class _Status:
        COMPLETED = "completed"
        FAILED = "failed"
        CANCELLED = "cancelled"

    monkeypatch.setattr(
        "astrbot_plugin_maid_agent.main.resolve_agent_turn_api",
        lambda: (lambda text: {"plain": text}, _Status, lambda content: f"CHAIN:{content}"),
    )

    db = Database(tmp_path / "wake_repair.sqlite")
    store = SessionStore(tmp_path, db)
    mux = SimpleNamespace(publish=Mock())
    host = SimpleNamespace(publish=Mock())
    try:
        sent: list = []

        class _SingleOutputRun:
            async def events(self):
                yield SimpleNamespace(
                    type="output.ready",
                    payload=SimpleNamespace(target_umo="qq:FriendMessage:50", source="reply", content="已送达"),
                )

            async def result(self):
                return SimpleNamespace(status=_Status.COMPLETED, error=None, reason="completed")

        ctx = SimpleNamespace(
            conversation_manager=SimpleNamespace(get_curr_conversation_id=AsyncMock(return_value="cid-50")),
            agent=SimpleNamespace(run_turn=AsyncMock(return_value=_SingleOutputRun())),
            send_message=AsyncMock(side_effect=lambda umo, chain: sent.append((umo, chain)) or True),
        )
        registry = DriverRegistry(ctx, store, mux, host, MaidModeConfig())
        state = registry.chats.ensure("qq:FriendMessage:50", "cid-50")
        log = store.create_session(meta={"umo": "qq:FriendMessage:50", "agentName": "butler", "deliveryStatus": "pending"})
        driver = registry.attach(log.session_id)
        task = registry.tasks.create(
            scope=registry.chats.key("qq:FriendMessage:50"),
            epoch=state["epoch"],
            umo="qq:FriendMessage:50",
            conversation_id="cid-50",
            branch="b1",
            request="查一下",
            strength="chat",
        )
        task["sessionId"] = log.session_id
        task["assignments"] = [{"id": "a1", "report": {"id": "r1", "state": "ready", "summary": "ok"}}]
        registry.tasks.save(task)

        plugin = object.__new__(MaidAgent)
        plugin.db = db
        plugin.context = ctx
        plugin.maid_mode_config = MaidModeConfig()
        plugin.registry = registry

        # Fail emit_delivery once on "sent" AFTER relay already committed receipt.
        orig_emit = driver.emit_delivery
        fail_once = {"sent": True}

        async def _flaky_emit(channel: str, status: str, error: str = "") -> None:
            if status == "sent" and fail_once["sent"]:
                fail_once["sent"] = False
                raise RuntimeError("transient status write error")
            await orig_emit(channel, status, error)

        driver.emit_delivery = _flaky_emit
        payload = {"task_id": task["taskId"], "report_id": "r1", "kind": "result"}
        with pytest.raises(RuntimeError, match="transient status write error"):
            await plugin._wake_main_agent(payload, "wake-sent-1")
        assert len(sent) == 1
        assert log.load_meta()["deliveryStatus"] == "failed"

        # Retry repairs deliveryStatus back to "sent" without resending or rerunning model.
        await plugin._wake_main_agent(payload, "wake-sent-1")
        assert len(sent) == 1
        assert ctx.agent.run_turn.await_count == 1
        assert log.load_meta()["deliveryStatus"] == "sent"

        # Deliberately skipped wake (reason="skipped") repairs to "skipped", distinct from "sent".
        class _SkippedRun:
            async def events(self):
                if False:
                    yield

            async def result(self):
                return SimpleNamespace(status=_Status.COMPLETED, error=None, reason="skipped")

        ctx.agent.run_turn = AsyncMock(return_value=_SkippedRun())
        fail_skip = {"skipped": True}

        async def _flaky_emit_skip(channel: str, status: str, error: str = "") -> None:
            if status == "skipped" and fail_skip["skipped"]:
                fail_skip["skipped"] = False
                raise RuntimeError("transient skip status error")
            await orig_emit(channel, status, error)

        driver.emit_delivery = _flaky_emit_skip
        with pytest.raises(RuntimeError, match="transient skip status error"):
            await plugin._wake_main_agent(payload, "wake-skip-1")
        assert log.load_meta()["deliveryStatus"] == "failed"

        await plugin._wake_main_agent(payload, "wake-skip-1")
        assert log.load_meta()["deliveryStatus"] == "skipped"

        # Stale retry after partial delivery preserves partial-delivery True outcome without sending remaining item.
        class _TwoOutputRun:
            async def events(self):
                yield SimpleNamespace(
                    type="output.ready",
                    payload=SimpleNamespace(target_umo="qq:FriendMessage:50", source="tool", content="part-1"),
                )
                yield SimpleNamespace(
                    type="output.ready",
                    payload=SimpleNamespace(target_umo="qq:FriendMessage:50", source="tool", content="part-2"),
                )

            async def result(self):
                return SimpleNamespace(status=_Status.COMPLETED, error=None, reason="completed")

        sent_partial: list = []

        async def _send_first_only(_umo, chain):
            if "part-2" in chain:
                return False
            sent_partial.append(chain)
            return True

        ctx.agent.run_turn = AsyncMock(return_value=_TwoOutputRun())
        ctx.send_message = AsyncMock(side_effect=_send_first_only)
        with pytest.raises(RuntimeError, match="未投递"):
            await plugin._relay_report(task, {"state": "ready", "summary": "ok"}, "result", "wake-partial-stale")
        assert sent_partial == ["CHAIN:part-1"]

        # Conversation switches before retry: must return True (part-1 delivered) and NOT send part-2.
        ctx.conversation_manager.get_curr_conversation_id = AsyncMock(return_value="cid-switched")
        ctx.send_message = AsyncMock(side_effect=AssertionError("must not send part-2 after conversation switch"))
        assert (
            await plugin._relay_report(task, {"state": "ready", "summary": "ok"}, "result", "wake-partial-stale")
            is True
        )
        assert plugin._receipt_outcome("wake-partial-stale") == "sent"
    finally:
        db.close()
