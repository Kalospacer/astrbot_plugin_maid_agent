from dataclasses import replace

import pytest
from astrbot_plugin_maid_agent.orchestrator.gate import (
    OrchestratorGateToolExecutor,
    Phase,
    PhaseState,
    filter_toolset_for_phase,
)
from astrbot_plugin_maid_agent.orchestrator.store import EffectiveOrchestratorConfig

from astrbot.core.agent.tool import FunctionTool, ToolSet

CONFIG = EffectiveOrchestratorConfig(True, "e", 2, ("new_mcp", "maid_agent"), ())


def tool(name):
    return FunctionTool(name=name, description=name, parameters={"type": "object"})


def test_dynamic_allowlists_are_isolated():
    tools = ToolSet()
    for name in (
        "new_mcp",
        "tomorrow_plugin",
        "maid_agent",
        "send_message_to_user",
        "maid_read",
        "maid_report",
        "enter_plan_mode",
        "exit_plan_mode",
        "disabled",
    ):
        tools.add_tool(tool(name))
    tools.get_tool("disabled").active = False
    planner = filter_toolset_for_phase(tools, Phase.PLAN, CONFIG)
    executor = filter_toolset_for_phase(tools, Phase.EXECUTION, CONFIG)
    assert set(planner.names()) == {"new_mcp", "maid_agent", "exit_plan_mode"}
    assert set(executor.names()) == {"new_mcp", "tomorrow_plugin", "maid_agent", "enter_plan_mode"}
    assert planner.get_tool("exit_plan_mode").parameters["required"] == ["plan"]
    assert executor.get_tool("enter_plan_mode").parameters["required"] == ["reason"]
    assert len(tools) == 9
    explicit = replace(CONFIG, plan_tools=(), exec_tools=("tomorrow_plugin", "maid_read"))
    assert filter_toolset_for_phase(tools, Phase.PLAN, explicit).names() == ["exit_plan_mode"]
    assert filter_toolset_for_phase(tools, Phase.EXECUTION, explicit).names() == [
        "tomorrow_plugin",
        "enter_plan_mode",
    ]


async def call(gate, name, **args):
    [result] = [item async for item in gate.execute(tool(name), None, **args)]
    return result


@pytest.mark.asyncio
async def test_physical_refusals_precede_dispatch():
    state = PhaseState()
    gate = OrchestratorGateToolExecutor(replace(CONFIG, exec_tools=("maid_agent",)), state)
    for name in ("new_writer", "enter_plan_mode", "maid_read"):
        result = await call(gate, name)
        assert result.isError
        assert result.content[0].text == (
            f"Plan mode is on, and {name} changes the workspace. Plan mode is read-only: "
            "finish the plan and call exit_plan_mode with it; the execution model makes the changes."
        )
    assert (await call(gate, "exit_plan_mode", plan=" ")).isError
    assert not (await call(gate, "exit_plan_mode", plan="do")).isError
    assert state.handoff == "do"
    assert (await call(gate, "new_mcp")).isError
    state.handoff = None
    state.phase = Phase.EXECUTION
    for name in ("exit_plan_mode", "new_mcp", "maid_report", "send_message_to_user"):
        assert (await call(gate, name)).isError
    state.handback_pending = True
    result = await call(gate, "maid_agent")
    assert result.content[0].text == (
        "A plan review is due: maid_agent is refused until you hand back. "
        "Call enter_plan_mode now with a status report (what is done, what was verified, "
        "what remains); the planning model returns a plan to continue from."
    )
    assert (await call(gate, "enter_plan_mode", report="wrong parameter")).isError
    assert state.handoff is None
    assert not (await call(gate, "enter_plan_mode", reason="done")).isError
    assert state.handoff == "done"
