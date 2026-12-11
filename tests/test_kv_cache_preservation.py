"""Regression tests for main-conversation KV-cache preservation and empty dispatch_rules handling."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from astrbot_plugin_maid_agent import astrbot_compat as compat
from astrbot_plugin_maid_agent.config import DispatchRule, MaidModeConfig
from astrbot_plugin_maid_agent.harness.admission import DISPATCH_GUIDE
from astrbot_plugin_maid_agent.harness.db import Database
from astrbot_plugin_maid_agent.main import MaidAgent


def _make_plugin(tmp_path, *, config: MaidModeConfig | None = None, ctx=None):
    db = Database(tmp_path / "kv_cache_test.sqlite")
    plugin = object.__new__(MaidAgent)
    plugin.db = db
    plugin.config = {}
    plugin.maid_mode_config = config or MaidModeConfig()
    plugin.context = ctx or SimpleNamespace(
        conversation_manager=SimpleNamespace(
            get_curr_conversation_id=AsyncMock(return_value="cid-1")
        ),
        get_llm_tool_manager=lambda: SimpleNamespace(func_list=[]),
        get_config=lambda umo=None: {},
    )
    plugin.registry = SimpleNamespace(epoch_active=lambda umo, ep: ep == 1)
    return plugin, db


def _sample_tools() -> compat.ToolSet:
    return compat.ToolSet(
        [
            compat.FunctionTool(name="maid_agent", description="", parameters={}),
            compat.FunctionTool(name="maid_send_message", description="", parameters={}),
            compat.FunctionTool(name="maid_report", description="", parameters={}),
            compat.FunctionTool(name="maid_read", description="", parameters={}),
            compat.FunctionTool(name="transfer_to_butler", description="", parameters={}),
            compat.FunctionTool(name="web_search", description="", parameters={}),
            compat.FunctionTool(name="send_message_to_user", description="", parameters={}),
        ]
    )


def _part_text_and_temp(part) -> tuple[str, bool]:
    if isinstance(part, dict):
        return str(part.get("text", "")), bool(part.get("_no_save", False))
    dumped = part.model_dump_for_context() if hasattr(part, "model_dump_for_context") else {}
    return str(getattr(part, "text", dumped.get("text", ""))), bool(
        getattr(part, "_no_save", dumped.get("_no_save", False))
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("hide_native", [False, True])
@pytest.mark.parametrize("with_enabled_rule", [False, True])
async def test_v430_relay_turn_matches_normal_turn_tools_and_system_prompt(
    tmp_path, hide_native: bool, with_enabled_rule: bool
):
    """Report-back turns must preserve req.func_tool & req.system_prompt identically to normal turns."""
    rules = (
        (
            DispatchRule(
                id="r-code",
                name="代码排查",
                instruction="仅在需要查代码时派发",
                enabled=True,
            ),
        )
        if with_enabled_rule
        else ()
    )
    cfg = MaidModeConfig(
        hide_native_tools=hide_native,
        hide_transfer_tools=True,
        native_tool_whitelist=("send_message_to_user",),
        dispatch_rules=rules,
    )
    plugin, db = _make_plugin(tmp_path, config=cfg)
    try:
        normal_event = SimpleNamespace(
            unified_msg_origin="qq:FriendMessage:1",
            platform_meta=SimpleNamespace(support_proactive_message=True),
            get_extra=lambda key, default=None: default,
            stop_event=Mock(),
        )
        normal_req = SimpleNamespace(
            contexts=[{"role": "user", "content": "hi"}],
            extra_user_content_parts=[],
            func_tool=_sample_tools(),
            system_prompt="Base Persona Prompt",
        )
        await plugin._on_main_llm_request(normal_event, normal_req)

        note = {
            "epoch": 1,
            "conversation_id": "cid-1",
            "summary": "[管家任务通知] 完成",
            "instruction": "请简短转述管家的报告。",
        }
        relay_event = SimpleNamespace(
            unified_msg_origin="qq:FriendMessage:1",
            platform_meta=SimpleNamespace(support_proactive_message=True),
            get_extra=lambda key, default=None: (
                {"maid_notification": note} if key == "agent_metadata" else default
            ),
            stop_event=Mock(),
        )
        relay_tools = _sample_tools()
        relay_req = SimpleNamespace(
            contexts=[{"role": "user", "content": "hi"}],
            extra_user_content_parts=[],
            func_tool=relay_tools,
            system_prompt="Base Persona Prompt",
        )
        await plugin._on_main_llm_request(relay_event, relay_req)

        # Prefix parity: tools & system_prompt MUST match normal turns byte-for-byte
        assert relay_req.func_tool is relay_tools
        assert [t.name for t in relay_req.func_tool.tools] == [
            t.name for t in normal_req.func_tool.tools
        ]
        assert relay_req.system_prompt == normal_req.system_prompt

        # Guidance lives in temporary user-side content part (never saved to history)
        assert len(relay_req.extra_user_content_parts) == 1
        text, is_temp = _part_text_and_temp(relay_req.extra_user_content_parts[0])
        assert "请简短转述管家的报告" in text
        assert "不要调用与转述无关的其他工具" in text
        assert is_temp is True
    finally:
        db.close()


@pytest.mark.asyncio
async def test_empty_or_disabled_dispatch_rules_skip_system_prompt_injection(tmp_path):
    """Empty or all-disabled dispatch_rules must NOT inject DISPATCH_GUIDE into req.system_prompt."""
    # 1. Empty dispatch_rules
    plugin_empty, db1 = _make_plugin(tmp_path / "empty", config=MaidModeConfig(dispatch_rules=()))
    # 2. Only disabled dispatch_rules
    disabled_rule = DispatchRule(
        id="r-disabled",
        name="关闭规则",
        instruction="不应注入",
        enabled=False,
    )
    plugin_disabled, db2 = _make_plugin(
        tmp_path / "disabled", config=MaidModeConfig(dispatch_rules=(disabled_rule,))
    )
    # 3. Active dispatch_rules
    enabled_rule = DispatchRule(
        id="r-active",
        name="启用规则",
        instruction="查资料时派发",
        enabled=True,
    )
    plugin_enabled, db3 = _make_plugin(
        tmp_path / "enabled",
        config=MaidModeConfig(dispatch_rules=(disabled_rule, enabled_rule)),
    )
    try:
        event = SimpleNamespace(
            unified_msg_origin="qq:FriendMessage:1",
            platform_meta=SimpleNamespace(support_proactive_message=True),
            get_extra=lambda key, default=None: default,
            stop_event=Mock(),
        )

        req_empty = SimpleNamespace(
            contexts=[],
            extra_user_content_parts=[],
            func_tool=_sample_tools(),
            system_prompt="Persona Only",
        )
        await plugin_empty._on_main_llm_request(event, req_empty)
        assert req_empty.system_prompt == "Persona Only"
        assert DISPATCH_GUIDE not in req_empty.system_prompt
        # Tool parameter description helper still remains non-empty for schema patching
        assert DISPATCH_GUIDE in plugin_empty._dispatch_guide()

        req_disabled = SimpleNamespace(
            contexts=[],
            extra_user_content_parts=[],
            func_tool=_sample_tools(),
            system_prompt="Persona Only",
        )
        await plugin_disabled._on_main_llm_request(event, req_disabled)
        assert req_disabled.system_prompt == "Persona Only"

        req_enabled = SimpleNamespace(
            contexts=[],
            extra_user_content_parts=[],
            func_tool=_sample_tools(),
            system_prompt="Persona Only",
        )
        await plugin_enabled._on_main_llm_request(event, req_enabled)
        assert req_enabled.system_prompt.startswith("Persona Only\n\n")
        assert DISPATCH_GUIDE in req_enabled.system_prompt
        assert "r-active" in req_enabled.system_prompt
        assert "r-disabled" not in req_enabled.system_prompt
    finally:
        db1.close()
        db2.close()
        db3.close()


@pytest.mark.asyncio
async def test_v429_relay_does_not_preseed_single_tool_and_keeps_canonical_tool_order(
    tmp_path, monkeypatch
):
    """AstrBot <=4.29 relay path must not pre-seed req.func_tool=[send_tool] before build_main_agent."""
    observed_pre_build_func_tool: list = []
    observed_post_build_tools: list[list[str]] = []
    observed_prompts: list[str] = []
    conv_obj = SimpleNamespace(history=json.dumps([{"role": "user", "content": "hi"}]))

    class _FakeConvMgr:
        async def get_curr_conversation_id(self, umo):
            return "cid-429"

        async def get_conversation(self, umo, cid):
            return conv_obj

        async def update_conversation(self, umo, cid, history=None):
            return None

    class _FakeSendTool(compat.FunctionTool):
        def __init__(self):
            super().__init__(name="send_message_to_user", description="", parameters={})

    class _FakeRunner:
        def __init__(self, req):
            self._req = req
            self._done = False

        def done(self):
            return self._done

        async def step(self):
            observed_post_build_tools.append([t.name for t in self._req.func_tool.tools])
            self._done = True
            if False:
                yield

        def get_final_llm_resp(self):
            return SimpleNamespace(completion_text="好的，转述完成")

        def request_stop(self):
            self._done = True

    class _FakeCronEvent:
        def __init__(self, **kwargs):
            self._has_send_oper = False

    @asynccontextmanager
    async def _fake_lock(_umo):
        yield

    async def _fake_build_main_agent(*, event, plugin_context, config, req):
        observed_pre_build_func_tool.append(req.func_tool)
        observed_prompts.append(req.prompt)
        # Simulate canonical persona tool assembly (persona tools first, then proactive tool)
        persona_tools = _sample_tools()
        if req.func_tool is None:
            req.func_tool = persona_tools
        else:
            req.func_tool.merge(persona_tools)
        return SimpleNamespace(agent_runner=_FakeRunner(req), provider_request=req)

    async def _fake_persist(conv_mgr, *, event, req, summary_note):
        conv_obj.history = json.dumps([{"role": "assistant", "content": summary_note}])

    monkeypatch.setattr(
        "astrbot_plugin_maid_agent.main.resolve_legacy_relay_api",
        lambda: {
            "MainAgentBuildConfig": lambda **kw: SimpleNamespace(**kw),
            "build_main_agent": _fake_build_main_agent,
            "CronMessageEvent": _FakeCronEvent,
            "persist_agent_history": _fake_persist,
            "SendMessageToUserTool": _FakeSendTool,
            "MessageSession": SimpleNamespace(
                from_str=lambda u: SimpleNamespace(message_type="FriendMessage")
            ),
            "ProviderRequest": lambda: SimpleNamespace(
                conversation=None, contexts=[], prompt="", func_tool=None
            ),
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
        send_message=AsyncMock(return_value=True),
    )
    cfg = MaidModeConfig(hide_native_tools=False, hide_transfer_tools=True)
    plugin, db = _make_plugin(tmp_path, config=cfg, ctx=ctx)
    try:
        task = {
            "taskId": "t429-kv",
            "umo": "qq:FriendMessage:429",
            "conversationId": "cid-429",
            "epoch": 1,
            "description": "查资料",
        }
        report = {"state": "ready", "summary": "结果 OK"}
        assert await plugin._relay_report(task, report, "result", "key-429-kv") is True
        # req.func_tool must NOT be pre-seeded before build_main_agent
        assert observed_pre_build_func_tool == [None]
        # Canonical ordering preserved & policy applied (worker-only & transfer tools removed)
        assert observed_post_build_tools == [
            ["maid_agent", "maid_send_message", "web_search", "send_message_to_user"]
        ]
        assert "不要调用与转述无关的其他工具" in observed_prompts[0]
    finally:
        db.close()


@pytest.mark.asyncio
async def test_v430_relay_turn_syncs_updated_config_from_store(tmp_path):
    """Relay turns must sync updated store config so tools & system_prompt stay aligned with normal turns."""
    plugin, db = _make_plugin(
        tmp_path,
        config=MaidModeConfig(
            hide_native_tools=False,
            hide_transfer_tools=True,
            native_tool_whitelist=("send_message_to_user",),
            dispatch_rules=(),
        ),
    )
    plugin._patch_llm_tool_schemas = Mock()
    # User updated settings while a relay report was already queued
    plugin.config = {
        "hide_native_tools": True,
        "hide_transfer_tools": True,
        "native_tool_whitelist": ["send_message_to_user"],
        "dispatch_rules": [
            {
                "id": "r-sync",
                "name": "动态规则",
                "instruction": "查最新资料时派发",
                "enabled": True,
            }
        ],
    }
    try:
        note = {
            "epoch": 1,
            "conversation_id": "cid-1",
            "summary": "[管家任务通知] 完成",
            "instruction": "请简短转述管家的报告。",
        }
        relay_event = SimpleNamespace(
            unified_msg_origin="qq:FriendMessage:1",
            platform_meta=SimpleNamespace(support_proactive_message=True),
            get_extra=lambda key, default=None: (
                {"maid_notification": note} if key == "agent_metadata" else default
            ),
            stop_event=Mock(),
        )
        relay_req = SimpleNamespace(
            contexts=[{"role": "user", "content": "hi"}],
            extra_user_content_parts=[],
            func_tool=_sample_tools(),
            system_prompt="Base Persona Prompt",
        )
        await plugin._on_main_llm_request(relay_event, relay_req)

        # Updated hide_native_tools=True stripped web_search, and updated dispatch_rules injected guide
        assert [t.name for t in relay_req.func_tool.tools] == [
            "maid_agent",
            "maid_send_message",
            "send_message_to_user",
        ]
        assert DISPATCH_GUIDE in relay_req.system_prompt
        assert "r-sync" in relay_req.system_prompt
    finally:
        db.close()
