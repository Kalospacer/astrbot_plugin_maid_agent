"""Private handoff tools: exposed on the current main runner, never registered globally."""

from __future__ import annotations

from astrbot.core.agent.tool import FunctionTool

from ..constants import ENTER_PLAN_MODE_TOOL_NAME, EXIT_PLAN_MODE_TOOL_NAME


def exit_plan_mode(plan: str) -> str:
    if not isinstance(plan, str) or not plan.strip():
        raise ValueError("exit_plan_mode requires a non-empty plan.")
    return plan


def enter_plan_mode(reason: str) -> str:
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("enter_plan_mode requires a non-empty reason.")
    return reason


def handoff_tool(*, planning: bool) -> FunctionTool:
    if planning:
        name = EXIT_PLAN_MODE_TOOL_NAME
        description = (
            "Turn plan mode off and hand the plan to the execution model. This turn ends and "
            "the next one runs on a faster, cheaper model in this same conversation, which sees "
            "everything so far, including the plan given here. Call it once the plan is complete."
        )
        key = "plan"
        detail = (
            "The complete plan the execution model will carry out: ordered steps, the files "
            "and symbols each one touches, the exact changes, how to verify, and the pitfalls "
            "you found. It is the hand-off; nothing you know that is not in it or in the "
            "conversation survives."
        )
    else:
        name = ENTER_PLAN_MODE_TOOL_NAME
        description = (
            "Turn plan mode back on and hand back to the planning model. This turn ends and "
            "the next one runs on the planning model in this same conversation, which sees "
            "everything so far. Use it when carrying out the plan needs a design decision the "
            'plan did not make, and whenever a hidden "[plan review due]" message asks you to, '
            "with a status report as the reason. A new user message starts in plan mode on its own."
        )
        key = "reason"
        detail = (
            "What needs a decision from the planning model: what you found, what the plan "
            "assumed, and the options you see."
        )
    return FunctionTool(
        name=name,
        description=description,
        parameters={
            "type": "object",
            "properties": {key: {"type": "string", "description": detail}},
            "required": [key],
        },
    )
