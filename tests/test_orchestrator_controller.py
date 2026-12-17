"""Exercise the installed 4.28 tool loop, replacing only external services."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from astrbot_plugin_maid_agent import main
from astrbot_plugin_maid_agent.config import MaidModeConfig
from astrbot_plugin_maid_agent.orchestrator import controller as module
from astrbot_plugin_maid_agent.orchestrator.controller import (
    OrchestratorController,
    history_messages,
)
from astrbot_plugin_maid_agent.orchestrator.gate import Phase
from astrbot_plugin_maid_agent.orchestrator.store import EffectiveOrchestratorConfig

from astrbot.core.agent.message import Message
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
from astrbot.core.agent.tool import FunctionTool, ToolSet
from astrbot.core.astr_agent_hooks import MAIN_AGENT_HOOKS
from astrbot.core.astr_agent_tool_exec import FunctionToolExecutor
from astrbot.core.message.message_event_result import MessageEventResult, ResultContentType
from astrbot.core.pipeline.process_stage import follow_up
from astrbot.core.provider.entities import LLMResponse, ProviderRequest, TokenUsage
from astrbot.core.star.star_handler import EventType


class Event:
    unified_msg_origin = "qq:FriendMessage:1"
    _has_send_oper = False
    call_llm = False
    is_at_or_wake_command = True
    message_str = "task"
    plugins_name = []

    def __init__(self):
        self.data = {}
        self.get_extra = self.data.get
        self.set_extra = self.data.__setitem__
        self.get_sender_id = lambda: "1"
        self.get_message_str = lambda: self.message_str
        self.get_platform_name = self.get_platform_id = lambda: "qq"
        self.is_stopped = lambda: False
        self.stop_event = Mock()
        self.plain_result = lambda text: MessageEventResult().message(text)
        self.message_obj = SimpleNamespace(message_id="id", message=[])
        self.trace = Mock()
        self.platform_meta = SimpleNamespace(support_streaming_message=True)
        self.send_typing = AsyncMock()
        self.stop_typing = AsyncMock()
        self.send = AsyncMock()
        self.result = None

    def set_result(self, result):
        self.result = result

    def get_result(self):
        return self.result

    def clear_result(self):
        self.result = None


def call(name, index, **args):
    return LLMResponse(
        role="assistant",
        tools_call_name=[name],
        tools_call_ids=[str(index)],
        tools_call_args=[args],
        usage=TokenUsage(output=1),
    )


def answer(text="finished"):
    return LLMResponse(role="assistant", completion_text=text, usage=TokenUsage(output=1))


class Provider:
    def __init__(self, name, replies):
        self.provider_config = {"id": name}
        self.meta = lambda: SimpleNamespace(id=name)
        self.get_model = lambda: name
        self.replies = iter(replies)
        self.calls = []

    async def text_chat(self, *, contexts, func_tool, **_):
        self.calls.append(([m.content for m in contexts], func_tool.names() if func_tool else []))
        reply = next(self.replies)
        return await reply() if callable(reply) else reply

    async def text_chat_stream(self, **kwargs):
        reply = await self.text_chat(**kwargs)
        if reply.completion_text:
            yield LLMResponse(
                role="assistant", completion_text=reply.completion_text, is_chunk=True
            )
        yield reply


class Probe(FunctionTool):
    async def call(self, context, **_):
        context.context.event.data["probe"] = context.context.event.data.get("probe", 0) + 1
        return "ok"


def make_runner(event, provider, *, streaming=False, hooks=None):
    runner = ToolLoopAgentRunner()
    req = ProviderRequest(
        prompt="task",
        system_prompt="persona",
        func_tool=ToolSet(
            tools=[Probe(name="probe", description="probe", parameters={"type": "object"})]
        ),
        conversation=SimpleNamespace(cid="real", user_id="master", token_usage=0),
    )
    reset = runner.reset(
        provider=provider,
        request=req,
        run_context=ContextWrapper(context=SimpleNamespace(event=event)),
        tool_executor=FunctionToolExecutor(),
        agent_hooks=hooks or MAIN_AGENT_HOOKS,
        streaming=streaming,
    )
    return SimpleNamespace(agent_runner=runner, provider_request=req, reset_coro=reset)


async def new_controller(planner_replies, execution_replies, *, cadence=1, max_steps=12):
    event = Event()
    planner = Provider("P", planner_replies)
    executor = Provider("E", execution_replies)
    config = EffectiveOrchestratorConfig(True, "E", cadence, (), ())
    hooks = SimpleNamespace(
        on_agent_begin=AsyncMock(),
        on_agent_done=AsyncMock(),
        on_tool_start=AsyncMock(),
        on_tool_end=AsyncMock(),
    )
    build = make_runner(event, planner, hooks=hooks)
    await build.reset_coro
    return OrchestratorController(build.agent_runner, config, planner, executor, max_steps), event


async def drive(controller):
    for _ in range(controller.max_steps + 1):
        async for _response in controller.step():
            pass
        if controller.done():
            return
    pytest.fail("run did not finish within the shared limit")


@pytest.mark.asyncio
async def test_switch_cadence_gate_callbacks_and_master_history(monkeypatch):
    runner, event = await new_controller(
        [call("exit_plan_mode", 1, plan="read"), answer()],
        [call("probe", 2), call("probe", 3), call("enter_plan_mode", 4, reason="verified")],
    )
    await drive(runner)
    assert runner.handoffs == 2 and runner.steps == 5
    assert event.data["probe"] == 1
    p, e = runner.providers[Phase.PLAN], runner.providers[Phase.EXECUTION]
    assert p.calls[0][1] == ["exit_plan_mode"]
    assert "## Plan mode" in p.calls[0][0][0]
    assert e.calls[0][1] == ["probe", "enter_plan_mode"]
    assert "## Execution mode" in e.calls[0][0][0]
    assert "<plan>\nread\n</plan>" in e.calls[0][0][-1]
    assert "[plan review due] 1 invocations" in e.calls[1][0][-1]
    assert "A plan review is due: probe is refused" in e.calls[2][0][-1]
    assert "<report>\nverified\n</report>" in p.calls[1][0][-1]
    assert runner.agent_hooks.on_tool_start.await_count == 4
    assert runner.agent_hooks.on_tool_end.await_count == 4
    runner.agent_hooks.on_agent_done.assert_awaited_once()
    manager = SimpleNamespace(update_conversation=AsyncMock())
    recorder = AsyncMock()
    monkeypatch.setattr(module, "db_helper", SimpleNamespace(insert_provider_stat=recorder))
    await runner.persist(manager, event)
    sent = manager.update_conversation.await_args
    assert sent.args == ("master", "real")
    history = json.dumps(sent.kwargs["history"])
    assert "exit_plan_mode" in history and "enter_plan_mode" in history
    assert "plan review due" not in history and "<plan>" not in history and "persona" not in history
    assert {
        c.kwargs["provider_id"]: c.kwargs["stats"]["token_usage"]["output"]
        for c in recorder.await_args_list
    } == {"P": 2, "E": 3}


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [0, 1, 3, 12])
async def test_budget_or_six_handoffs_force_tool_free_planner(limit):
    handoffs = min(limit, 6)
    planner = [call("exit_plan_mode", i, plan="go") for i in range(0, handoffs, 2)]
    executor = [call("enter_plan_mode", i, reason="review") for i in range(1, handoffs, 2)]
    runner, _ = await new_controller([*planner, answer()], executor, max_steps=limit)
    await drive(runner)
    assert runner.steps == handoffs + 1 and runner.handoffs == handoffs
    assert runner.providers[Phase.PLAN].calls[-1][1] == []
    assert runner.state.summarizing and runner.state.phase == Phase.PLAN
    assert runner.runner.get_final_llm_resp().completion_text == "finished"
    assert "Maximum tool call limit" not in json.dumps(
        history_messages(runner.run_context.messages)
    )


def test_history_filters_protocol_roles_only():
    messages = [Message(role="system", content="first"), Message(role="user", content="real")]
    for role in ["tool", "user", "assistant", "system"]:
        message = Message(role=role, content="hidden")
        message._no_save = True
        messages.append(message)
    messages.append(Message(role="system", content="keep me"))
    assert [item["content"] for item in history_messages(messages)] == ["real", "keep me"]


@pytest.mark.asyncio
async def test_execution_follow_up_is_consumed_once_before_lock():
    started, release = asyncio.Event(), asyncio.Event()

    async def blocked():
        started.set()
        await release.wait()
        return call("probe", 2)

    controller, event = await new_controller(
        [call("exit_plan_mode", 1, plan="go"), answer()],
        [blocked, call("enter_plan_mode", 3, reason="paused")],
        cadence=0,
    )
    follow_up.register_active_runner(event.unified_msg_origin, controller.proxy)
    run = asyncio.create_task(drive(controller))
    try:
        await asyncio.wait_for(started.wait(), 5)
        second = Event()
        second.message_str = "change course"
        capture = follow_up.try_capture_follow_up(second)
        assert capture
        assert controller.state.interruption_pending and controller.state.handback_pending
        release.set()
        consumed, activated = await asyncio.wait_for(
            follow_up.prepare_follow_up_capture(capture), 5
        )
        assert consumed and not activated
        await follow_up.finalize_follow_up_capture(
            capture, activated=activated, consumed_marked=consumed
        )
        await run
        executor_turns = controller.providers[Phase.EXECUTION].calls
        assert "The user sent the message above" in executor_turns[1][0][-1]
        assert "probe" not in event.data
        assert not controller.state.handback_pending
        assert (
            json.dumps(history_messages(controller.run_context.messages)).count("change course")
            == 1
        )
    finally:
        release.set()
        follow_up.unregister_active_runner(event.unified_msg_origin, controller.proxy)
        if not run.done():
            run.cancel()
            await asyncio.gather(run, return_exceptions=True)


def plugin_with_providers(planner, executor):
    plugin = main.MaidAgent.__new__(main.MaidAgent)
    plugin.config = {}
    plugin.maid_mode_config = MaidModeConfig(
        orchestrator_enabled=True,
        orchestrator_executor_provider_id=executor.meta().id,
        hide_native_tools=True,
    )
    plugin.orchestrator_store = SimpleNamespace(get=lambda _umo: None)
    plugin.context = SimpleNamespace(
        get_all_providers=lambda: [planner, executor],
        get_using_provider_async=AsyncMock(return_value=planner),
        get_using_provider=lambda **_kwargs: planner,
        get_provider_by_id=lambda pid: {"P": planner, "E": executor}.get(pid),
        get_config=lambda **_kwargs: {"provider_settings": {}},
        conversation_manager=SimpleNamespace(update_conversation=AsyncMock()),
    )
    return plugin


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "flag",
    [
        "handlers_parsed_params",
        "irmia_wake",
        "_maid_relay",
        "call_llm",
        "_has_send_oper",
        "HeartbeatWakeEvent",
        "CronMessageEvent",
        "not_awake",
        "stopped",
        "same",
        "missing",
    ],
)
async def test_native_guards_do_not_take_over(flag):
    event = type(flag, (Event,), {})()
    if flag in {"call_llm", "_has_send_oper"}:
        setattr(event, flag, True)
    elif flag == "not_awake":
        event.is_at_or_wake_command = False
    elif flag == "stopped":
        event.is_stopped = lambda: True
    else:
        event.data[flag] = True
    plugin = plugin_with_providers(Provider("P", []), Provider("E", []))
    if flag == "same":
        plugin.maid_mode_config = main.replace(
            plugin.maid_mode_config, orchestrator_executor_provider_id="P"
        )
    if flag == "missing":
        plugin.context.get_all_providers = lambda: []
    assert [x async for x in plugin.orchestrate_main_chat(event)] == []
    event.send_typing.assert_not_awaited()
    event.stop_event.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("mia", [True, False])
async def test_native_delivery_final_hook_before_yield_and_stream(monkeypatch, mia):
    event = Event()
    planner = Provider(
        "P",
        [call("exit_plan_mode", 1, plan="go"), answer("[SILENT]" if mia else "stream")],
    )
    executor = Provider("E", [answer("LEAKED EXECUTOR REPORT")])
    plugin = plugin_with_providers(planner, executor)
    hooks = SimpleNamespace(
        on_agent_begin=AsyncMock(),
        on_agent_done=AsyncMock(
            side_effect=lambda *_: event.set_extra("irmia_final_llm_resp", True)
        ),
        on_tool_start=AsyncMock(),
        on_tool_end=AsyncMock(),
    )
    build = make_runner(event, planner, streaming=True, hooks=hooks)
    order = []

    async def hook(_event, kind, *args):
        order.append(kind)
        if kind == EventType.OnLLMRequestEvent:
            assert event.get_extra("_maid_orchestrator_active")
            (req,) = args
            # AstrMia binds the global conversation before the native deferred reset.
            req.conversation.user_id = "rebound"
            req.prompt = "bound prompt"
            if mia:
                event.set_extra("irmia_final_llm_resp", False)
            for name in ("maid_agent", "maid_read", "maid_report"):
                req.func_tool.add_tool(
                    FunctionTool(name=name, description=name, parameters={"type": "object"})
                )
            await plugin._on_main_llm_request(event, req)
            assert set(req.func_tool.names()) == {"probe", "maid_agent"}
        return False

    stage = SimpleNamespace(
        initialize=AsyncMock(),
        main_agent_cfg=main.internal.MainAgentBuildConfig(tool_call_timeout=30),
        streaming_response=True,
        max_step=10,
        show_tool_use=False,
        show_tool_call_result=False,
        show_reasoning=False,
        buffer_intermediate_messages=False,
        unsupported_streaming_strategy="turn_off",
    )
    factory = AsyncMock(return_value=build)
    monkeypatch.setattr(
        main,
        "internal",
        SimpleNamespace(
            InternalAgentSubStage=lambda: stage,
            decoded_blocked=set(),
            build_main_agent=factory,
        ),
    )
    monkeypatch.setattr(
        main,
        "SessionServiceManager",
        SimpleNamespace(should_process_llm_request=AsyncMock(return_value=True)),
    )
    monkeypatch.setattr(main, "call_event_hook", hook)
    monkeypatch.setattr(module, "db_helper", SimpleNamespace(insert_provider_stat=AsyncMock()))
    results = []
    async for _ in plugin.orchestrate_main_chat(event):
        result = event.get_result()
        assert result
        if mia:
            assert result.result_content_type == ResultContentType.LLM_RESULT
            assert event.get_extra("irmia_final_llm_resp")
            results.append(result.get_plain_text())
        else:
            assert result.result_content_type == ResultContentType.STREAMING_RESULT
            results.extend([chain.get_plain_text() async for chain in result.async_stream])
    assert results == (["[SILENT]"] if mia else ["stream"])
    assert order == [EventType.OnWaitingLLMRequestEvent, EventType.OnLLMRequestEvent]
    assert (
        factory.await_args.kwargs["provider"] is planner
        and not factory.await_args.kwargs["apply_reset"]
    )
    assert plugin.context.conversation_manager.update_conversation.await_args.args == (
        "rebound",
        "real",
    )
    assert "bound prompt" in json.dumps(planner.calls[0][0], default=str)
    assert "LEAKED EXECUTOR REPORT" not in json.dumps(
        plugin.context.conversation_manager.update_conversation.await_args.kwargs["history"],
        ensure_ascii=False,
    )
    assert event.call_llm
    event.stop_event.assert_not_called()
    event.send.assert_not_awaited()
    event.stop_typing.assert_awaited_once()


@pytest.mark.asyncio
async def test_executor_context_window_uses_metadata_and_fallback(monkeypatch):
    monkeypatch.setattr(module, "LLM_METADATAS", {"E-known": {"limit": {"context": 32768}}})
    event = Event()
    planner = Provider("P", [call("exit_plan_mode", 1, plan="do"), answer("done")])
    planner.provider_config["max_context_tokens"] = 200000

    # 1) executor 未手填 max_context_tokens，但命中 LLM_METADATAS
    executor_known = Provider("E-known", [answer("ok")])
    build = make_runner(event, planner)
    await build.reset_coro
    cfg = EffectiveOrchestratorConfig(True, "E-known", 5, (), ())
    seen_limits: list[int] = []
    ctrl = OrchestratorController(
        build.agent_runner, cfg, planner, executor_known, 12, fallback_max_context_tokens=65536
    )
    seen_limits.append(ctrl.runner.request_context_manager_config.max_context_tokens)
    for _ in range(ctrl.max_steps + 1):
        async for _resp in ctrl.step():
            pass
        seen_limits.append(ctrl.runner.request_context_manager_config.max_context_tokens)
        if ctrl.done():
            break
    assert seen_limits[0] == 200000
    assert 32768 in seen_limits

    # 2) executor 未手填且不在 LLM_METADATAS，应回退到 fallback_max_context_tokens 而非 0
    event2 = Event()
    planner2 = Provider("P", [call("exit_plan_mode", 1, plan="do"), answer("done")])
    planner2.provider_config["max_context_tokens"] = 200000
    executor_unknown = Provider("E-unknown", [answer("ok")])
    build2 = make_runner(event2, planner2)
    await build2.reset_coro
    cfg2 = EffectiveOrchestratorConfig(True, "E-unknown", 5, (), ())
    ctrl2 = OrchestratorController(
        build2.agent_runner, cfg2, planner2, executor_unknown, 12, fallback_max_context_tokens=65536
    )
    seen_limits2: list[int] = [ctrl2.runner.request_context_manager_config.max_context_tokens]
    for _ in range(ctrl2.max_steps + 1):
        async for _resp in ctrl2.step():
            pass
        seen_limits2.append(ctrl2.runner.request_context_manager_config.max_context_tokens)
        if ctrl2.done():
            break
    assert seen_limits2[0] == 200000
    assert 65536 in seen_limits2


@pytest.mark.asyncio
async def test_custom_prompts_and_executor_cannot_answer_directly():
    event = Event()
    planner = Provider("P", [call("exit_plan_mode", 1, plan="do work"), answer("michelle reply")])
    executor = Provider("E", [answer("internal executor report")])
    cfg = EffectiveOrchestratorConfig(
        True,
        "E",
        5,
        (),
        (),
        plan_prompt="CUSTOM PLAN PROMPT",
        execution_prompt="CUSTOM EXEC PROMPT",
    )
    hooks = SimpleNamespace(
        on_agent_begin=AsyncMock(),
        on_agent_done=AsyncMock(),
        on_tool_start=AsyncMock(),
        on_tool_end=AsyncMock(),
    )
    build = make_runner(event, planner, hooks=hooks)
    await build.reset_coro
    ctrl = OrchestratorController(build.agent_runner, cfg, planner, executor, 12)
    emitted = []
    for _ in range(ctrl.max_steps + 1):
        async for resp in ctrl.step():
            if resp.type == "llm_result":
                emitted.append(resp.data["chain"].get_plain_text())
        if ctrl.done():
            break
    assert emitted == ["michelle reply"]
    assert "CUSTOM PLAN PROMPT" in planner.calls[0][0][0]
    assert "CUSTOM EXEC PROMPT" in executor.calls[0][0][0]
    assert "<report>\ninternal executor report\n</report>" in planner.calls[1][0][-1]
    hooks.on_agent_done.assert_awaited_once()
