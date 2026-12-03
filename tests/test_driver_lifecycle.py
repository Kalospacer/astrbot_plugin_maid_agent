"""覆盖插件关闭时执行器退出，以及持久化任务的重载恢复。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import pytest_asyncio
from astrbot_plugin_maid_agent.config import MaidModeConfig
from astrbot_plugin_maid_agent.harness import contracts as c
from astrbot_plugin_maid_agent.harness.db import Database
from astrbot_plugin_maid_agent.harness.drivers import DriverRegistry, SessionDriver
from astrbot_plugin_maid_agent.harness.store import SessionStore
from astrbot_plugin_maid_agent.harness.tasks import (
    add_input,
    new_assignment,
    record_report,
    take_undelivered,
)


async def _execute_turn_probe(driver: SessionDriver, turn: int) -> dict:
    """替代外部模型执行，保留真实的 run_turn、收尾和 pump。"""
    probe = driver._test_execution
    probe.turns.append(turn)
    status = "completed"

    if probe.mode != "normal_resume" or turn > 2:
        probe.started.set()
        try:
            await probe.gate.wait()
        except asyncio.CancelledError:
            if probe.mode == "propagate":
                raise
            status = "interrupted"

    await driver._emit("turn/end", {"turn": turn, "reason": {"kind": status}})
    return {"status": status, "result": "", "error": ""}


@pytest_asyncio.fixture
async def driver_environment(tmp_path, monkeypatch):
    """提供真实临时存储与执行器，只替代外部模型和界面推送。"""
    db = Database(tmp_path / "maid.sqlite")
    store = SessionStore(tmp_path, db)
    context = SimpleNamespace()
    mux = SimpleNamespace(publish=Mock())
    host = SimpleNamespace(publish=Mock())
    registry = DriverRegistry(context, store, mux, host, MaidModeConfig())
    log = store.create_session(meta={"umo": "aiocqhttp:FriendMessage:114514", "sourceKind": "chat"})
    driver = registry.attach(log.session_id)
    driver._test_execution = SimpleNamespace(
        mode="consumed", started=asyncio.Event(), gate=asyncio.Event(), turns=[]
    )
    monkeypatch.setattr(SessionDriver, "_execute_turn", _execute_turn_probe)

    try:
        yield SimpleNamespace(
            db=db,
            store=store,
            context=context,
            mux=mux,
            host=host,
            registry=registry,
            driver=driver,
        )
    finally:
        if driver._task is not None and not driver._task.done():
            driver._task.cancel()
            await asyncio.gather(driver._task, return_exceptions=True)
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["idle", "propagate", "consumed", "normal_resume"])
async def test_shutdown_finishes_after_interrupt(driver_environment, mode):
    """取消是否被轮次消费都不妨碍关闭，正常轮次仍可连续执行。"""
    env = driver_environment
    driver = env.driver
    probe = driver._test_execution
    probe.mode = mode

    if mode == "idle":
        driver._kick()
        await asyncio.sleep(0)
    else:
        count = 3 if mode == "normal_resume" else 1
        for _ in range(count):
            driver.enqueue(
                c.user_message([c.text_block("生命周期测试")]),
                run_context={"task_id": ""},
            )
        await asyncio.wait_for(probe.started.wait(), timeout=1)
        assert probe.turns == list(range(1, count + 1))

    pump = driver._task
    await asyncio.wait_for(env.registry.shutdown(), timeout=1)

    assert pump is not None and pump.done()
    assert driver.state == "idle"
    assert not driver.inbox
    driver._kick()
    assert driver._task is pump
    assert driver._task.done()


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["unfinished", "pending", "waiting", "stopped"])
async def test_task_recovery_preserves_existing_semantics(driver_environment, state):
    """重新加载只重开未完成执行，保留排队和稳定点，不复活人工停止任务。"""
    env = driver_environment
    registry = env.registry
    umo = env.driver.umo
    chat = registry.chats.ensure(umo, "conversation-test")
    task = registry.tasks.create(
        scope=registry.chats.key(umo),
        epoch=chat["epoch"],
        umo=umo,
        conversation_id=chat["conversationId"],
        branch=c.new_id(),
        request="保留任务及上下文",
        strength="chat",
    )
    assignment = new_assignment(task, env.driver.session_id)
    add_input(task, "原始要求", human=True)

    if state == "pending":
        registry.queue_launch(task, assignment, human=False)
    else:
        assignment["state"] = "running"
        assignment["startedAt"] = c.now_ms()
        take_undelivered(task, assignment, read=True)
        if state == "waiting":
            report = record_report(task, state="waiting", summary="等待新输入")
            assignment["deliveredAt"] = report["at"] - 1
    registry.tasks.save(task)
    if state == "stopped":
        registry.stop_task(task)

    await asyncio.wait_for(registry.shutdown(), timeout=1)
    recovered = DriverRegistry(env.context, env.store, env.mux, env.host, MaidModeConfig())
    recovered.recover_open_tasks()
    recovered.recover_open_tasks()
    saved = recovered.tasks.get(task["taskId"])
    launches = recovered.effects.payloads("launch")

    assert saved["sessionId"] == env.driver.session_id
    assert saved["inputs"][0]["text"] == "原始要求"
    if state == "unfinished":
        assert len(saved["assignments"]) == 2
        assert saved["assignments"][0]["endedReason"] == "hostRestarted"
        assert saved["assignments"][1]["state"] == "pending"
        assert len(launches) == 1
        assert launches[0]["assignment_id"] == saved["assignments"][1]["id"]
    else:
        assert len(saved["assignments"]) == 1
        if state == "pending":
            assert saved["assignments"][0]["state"] == "pending"
            assert len(launches) == 1
        elif state == "waiting":
            assert saved["assignments"][0]["report"]["state"] == "waiting"
            assert launches == []
        else:
            assert saved["ended"]["outcome"] == "stopped"
            assert launches == []


def test_main_and_worker_keep_separate_tool_lists():
    """新版原生派发工具和普通工具不能绕过大小姐模式。"""
    from astrbot.api.agents import FunctionTool, ToolSet
    from astrbot_plugin_maid_agent.toolset_adapter import (
        _sanitize_child_toolset,
        apply_main_tool_policy,
    )

    tools = [
        FunctionTool(name=name, description="", parameters={})
        for name in ("maid_agent", "maid_report", "spawn_agent", "file_probe")
    ]
    main = apply_main_tool_policy(
        ToolSet(list(tools)), hide_native_tools=True, hide_transfer_tools=True
    )
    worker = _sanitize_child_toolset(ToolSet(list(tools)))

    assert {tool.name for tool in main.tools} == {"maid_agent"}
    assert {tool.name for tool in worker.tools} == {"maid_report", "file_probe"}


def test_plugin_main_loads_with_installed_astrbot():
    """运行真实的插件导入，不留已删除模块的依赖。"""
    from astrbot_plugin_maid_agent.main import MaidAgent

    assert MaidAgent.__name__ == "MaidAgent"


@pytest.mark.asyncio
async def test_default_worker_is_created_once_without_overwriting_existing_config(tmp_path):
    from astrbot.core.agent.config_store import AgentConfigStore
    from astrbot.core.db.sqlite import SQLiteDatabase
    from astrbot_plugin_maid_agent.maid_dispatcher import ensure_default_subagent

    db = SQLiteDatabase(str(tmp_path / "astrbot.db"))
    await db.initialize()
    try:
        store = AgentConfigStore(db)
        config = MaidModeConfig()
        assert await ensure_default_subagent(store, config)
        (worker,) = await store.list()
        assert worker.name == config.default_agent_name
        assert worker.config["persona"]["tools"] is None
        edited = worker.model_copy(update={"enabled": False, "name": "现有管家"})
        await store.save(edited)
        assert not await ensure_default_subagent(store, config)
        assert await store.list() == [edited]
    finally:
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_worker_consumes_running_follow_up_in_the_same_native_turn():
    from unittest.mock import AsyncMock, MagicMock

    from astrbot.core.platform.astr_message_event import AstrMessageEvent
    from astrbot.core.provider.entities import LLMResponse
    from astrbot.core.provider.provider import Provider
    from astrbot.core.star.context import Context
    from astrbot_plugin_maid_agent.maid_dispatcher import _build_runner

    entered = asyncio.Event()
    observed = []

    async def model_reply(**request):
        observed.append(request["contexts"])
        if len(observed) == 1:
            entered.set()
            await asyncio.Event().wait()
        return LLMResponse(role="assistant", completion_text="已收到补充")

    provider = MagicMock(spec=Provider)
    provider.provider_config = {"id": "test"}
    provider.get_model.return_value = "test"
    provider.text_chat = AsyncMock(side_effect=model_reply)
    event = MagicMock(spec=AstrMessageEvent)
    event.role = "member"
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

    async def step():
        async for _ in runner.step():
            pass

    task = asyncio.create_task(step())
    try:
        await asyncio.wait_for(entered.wait(), 3)
        ticket = runner.follow_up(message_text="照片别动")
        assert ticket is not None and not ticket.consumed
        await asyncio.wait_for(task, 3)
        assert ticket.consumed
        assert len(observed) == 2 and "照片别动" in repr(observed[-1])
        assert runner.get_final_llm_resp().completion_text == "已收到补充"
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_migrated_worker_without_persona_does_not_gain_all_tools(driver_environment):
    from unittest.mock import AsyncMock

    from astrbot.api.agents import StoredAgentConfig

    registry = driver_environment.registry
    record = StoredAgentConfig(
        runtime="astrbot",
        config_id="existing",
        name=registry.config.default_agent_name,
        config={"model": {"provider_id": "preserved"}, "persona": {"persona_id": ""}},
    )
    driver_environment.context.agent = SimpleNamespace(
        _runtimes={"astrbot": SimpleNamespace(agent_configs=SimpleNamespace(list=AsyncMock(return_value=[record])))}
    )
    with pytest.raises(ValueError, match="没有可验证的工具配置"):
        await registry.resolve_worker(record.name)


def test_whitelist_menu_keeps_saved_and_new_native_tool_options():
    from astrbot.api.agents import FunctionTool
    from astrbot.core.provider.func_tool_manager import FunctionToolManager
    from astrbot_plugin_maid_agent.main import MaidAgent

    manager = FunctionToolManager()
    manager.func_list.append(FunctionTool(name="plugin_example", description="", parameters={}))
    plugin = object.__new__(MaidAgent)
    plugin.context = SimpleNamespace(
        get_llm_tool_manager=lambda: manager,
        get_config=lambda: {"provider_settings": {"computer_use_runtime": "local"}},
    )
    plugin.maid_mode_config = MaidModeConfig(native_tool_whitelist=["already_saved"])
    plugin.config = SimpleNamespace(schema={"native_tool_whitelist": {}})
    options = plugin._refresh_tool_whitelist_schema_options()
    assert {"already_saved", "plugin_example", "astrbot_file_read_tool", "send_message_to_user"} <= set(options)
