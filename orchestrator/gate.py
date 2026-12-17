"""A visible phase-specific schema plus a second check immediately before dispatch."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from mcp.types import CallToolResult, TextContent

from astrbot.core.agent.tool import ToolSet
from astrbot.core.astr_agent_tool_exec import FunctionToolExecutor

from ..constants import (
    ENTER_PLAN_MODE_TOOL_NAME,
    EXIT_PLAN_MODE_TOOL_NAME,
    MAID_WORKER_ONLY_TOOL_NAMES,
    ORCHESTRATOR_TOOL_NAMES,
)
from .store import EffectiveOrchestratorConfig
from .tools import enter_plan_mode, exit_plan_mode, handoff_tool


class Phase(str, Enum):
    PLAN = "PLAN"
    EXECUTION = "EXECUTION"


@dataclass(slots=True)
class PhaseState:
    phase: Phase = Phase.PLAN
    handback_pending: bool = False
    interruption_pending: bool = False
    handoff: str | None = None
    summarizing: bool = False


def _allowed(name: str, phase: Phase, config: EffectiveOrchestratorConfig) -> bool:
    if name in MAID_WORKER_ONLY_TOOL_NAMES:
        return False
    if name in ORCHESTRATOR_TOOL_NAMES:
        return name == (
            EXIT_PLAN_MODE_TOOL_NAME if phase == Phase.PLAN else ENTER_PLAN_MODE_TOOL_NAME
        )
    if phase == Phase.PLAN:
        return name in config.plan_tools
    if name == "send_message_to_user":
        return False
    return not config.exec_tools or name in config.exec_tools


def filter_toolset_for_phase(
    tools: ToolSet | None, phase: Phase, config: EffectiveOrchestratorConfig
) -> ToolSet:
    selected = ToolSet()
    for tool in tools or ():
        if (
            tool.active
            and tool.name not in ORCHESTRATOR_TOOL_NAMES
            and _allowed(tool.name, phase, config)
        ):
            selected.add_tool(tool)
    selected.add_tool(handoff_tool(planning=phase == Phase.PLAN))
    return selected


def _result(text: str, *, error: bool = False) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=text)], isError=error)


class OrchestratorGateToolExecutor(FunctionToolExecutor):
    """State belongs to one turn, never to the module or shared tool registry."""

    def __init__(self, config: EffectiveOrchestratorConfig, state: PhaseState):
        self.config = config
        self.state = state

    def refusal(self, name: str) -> str | None:
        state = self.state
        if state.summarizing or state.handoff is not None:
            return f"{name} is refused: this turn has ended."
        if state.handback_pending and name != ENTER_PLAN_MODE_TOOL_NAME:
            return (
                f"A plan review is due: {name} is refused until you hand back. "
                "Call enter_plan_mode now with a status report (what is done, what was verified, "
                "what remains); the planning model returns a plan to continue from."
            )
        if _allowed(name, state.phase, self.config):
            return None
        if state.phase == Phase.PLAN:
            return (
                f"Plan mode is on, and {name} changes the workspace. Plan mode is read-only: "
                "finish the plan and call exit_plan_mode with it; the execution model makes the changes."
            )
        if name == "send_message_to_user":
            return (
                "Execution mode cannot send messages to users directly. "
                "Call enter_plan_mode with your findings so the planning model responds to the user."
            )
        return f"Plan mode is off, and {name} is not available in execution mode."

    async def execute(self, tool, run_context, **tool_args):
        if rejection := self.refusal(tool.name):
            yield _result(rejection, error=True)
            return
        if tool.name in ORCHESTRATOR_TOOL_NAMES:
            try:
                if tool.name == EXIT_PLAN_MODE_TOOL_NAME:
                    value = exit_plan_mode(tool_args.get("plan"))
                else:
                    value = enter_plan_mode(tool_args.get("reason"))
            except ValueError as exc:
                yield _result(str(exc), error=True)
                return
            # Commit only after the runner has recorded every tool result in the batch.
            self.state.handoff = value
            yield _result(
                "Plan handed off." if self.state.phase == Phase.PLAN else "Report handed back."
            )
            return
        async for item in super().execute(tool, run_context, **tool_args):
            yield item
