"""One AstrBot tool-loop trajectory shared by the two main-chat providers."""

from __future__ import annotations

import time

from astrbot.api import logger
from astrbot.core import db_helper
from astrbot.core.agent.message import (
    CheckpointData,
    CheckpointMessageSegment,
    Message,
    dump_messages_with_checkpoints,
)
from astrbot.core.agent.response import AgentStats
from astrbot.core.agent.runners.tool_loop_agent_runner import FollowUpTicket, ToolLoopAgentRunner
from astrbot.core.utils.llm_metadata import LLM_METADATAS

from ..constants import MAX_ORCHESTRATOR_HANDOFFS
from . import prompts
from .gate import OrchestratorGateToolExecutor, Phase, PhaseState, filter_toolset_for_phase
from .store import EffectiveOrchestratorConfig


def _protocol(content: str) -> Message:
    message = Message(role="system", content=content)
    message._no_save = True
    return message


def history_messages(messages: list[Message], checkpoint_id: str | None = None) -> list[dict]:
    saved = dump_messages_with_checkpoints(
        [
            message
            for index, message in enumerate(messages)
            if not message._no_save and not (index == 0 and message.role == "system")
        ]
    )
    if checkpoint_id:
        saved.append(
            CheckpointMessageSegment(content=CheckpointData(id=checkpoint_id)).model_dump()
        )
    return saved


class OrchestratorActiveRunnerProxy:
    """Accept follow-ups before the session lock. Consume only at a safe message boundary."""

    def __init__(self, controller: OrchestratorController):
        self.controller = controller
        self.run_context = controller.run_context
        self.pending: list[FollowUpTicket] = []
        self.next_seq = 0

    def request_stop(self):
        self.controller.request_stop()

    def follow_up(self, *, message_text: str) -> FollowUpTicket | None:
        text = message_text.strip()
        owner = self.controller
        if not text or owner.done() or owner.state.summarizing or owner.runner.done():
            return None
        ticket = FollowUpTicket(seq=self.next_seq, text=text)
        self.next_seq += 1
        self.pending.append(ticket)
        if owner.state.phase == Phase.EXECUTION:
            owner.state.interruption_pending = True
            owner.state.handback_pending = True
        return ticket

    def drain(self, *, consume: bool) -> None:
        for ticket in self.pending:
            if consume:
                self.run_context.messages.append(Message(role="user", content=ticket.text))
                ticket.consumed = True
            ticket.resolved.set()
        self.pending.clear()


class _TurnHooks:
    """Do not announce a final reply if the executor ignored a mandatory review."""

    def __init__(self, controller: OrchestratorController):
        self.controller = controller
        hooks = controller.agent_hooks
        self.on_agent_begin = hooks.on_agent_begin
        self.on_tool_start = hooks.on_tool_start
        self.on_tool_end = hooks.on_tool_end

    async def on_agent_done(self, run_context, llm_response):
        owner = self.controller
        if (
            owner.state.phase == Phase.EXECUTION or owner.must_continue()
        ) and not owner.runner.was_aborted():
            return
        await owner.agent_hooks.on_agent_done(run_context, llm_response)


def _resolve_max_context_tokens(provider, fallback_max_context_tokens: int = 128000) -> int:
    """按 AstrBot build_main_agent 同一规则解析模型上下文上限，避免未手填时回落为 0。"""
    configured = (getattr(provider, "provider_config", None) or {}).get("max_context_tokens", 0)
    if isinstance(configured, int) and not isinstance(configured, bool) and configured > 0:
        return configured
    model = provider.get_model() if callable(getattr(provider, "get_model", None)) else ""
    if model and (model_info := LLM_METADATAS.get(model)):
        limit = (model_info.get("limit") or {}).get("context", 0)
        if isinstance(limit, int) and not isinstance(limit, bool) and limit > 0:
            return limit
    return max(0, fallback_max_context_tokens)


class OrchestratorController:
    """Expose the runner surface used by AstrBot's run_agent without patching Core."""

    def __init__(
        self,
        runner: ToolLoopAgentRunner,
        config: EffectiveOrchestratorConfig,
        planner,
        executor,
        max_steps: int,
        *,
        fallback_max_context_tokens: int = 128000,
    ):
        self.runner = runner
        self.config = config
        self.providers = {Phase.PLAN: planner, Phase.EXECUTION: executor}
        planner_meta = getattr(planner, "meta", None)
        planner_id = planner_meta().id if callable(planner_meta) else "main"
        self.roles = {
            "planner": planner_id,
            "executor": config.executor_provider_id,
        }
        self.max_steps = max(0, max_steps)
        self.fallback_max_context_tokens = max(0, fallback_max_context_tokens)
        self.steps = self.handoffs = self.execution_invocations = 0
        self.state = PhaseState()
        self.run_context = runner.run_context
        self.req = runner.req
        self.streaming = runner.streaming
        self.agent_hooks = runner.agent_hooks
        self.original_tools = self.req.func_tool
        self.base_prompt = self.req.system_prompt or ""
        self.phase_stats: dict[Phase, AgentStats] = {}
        self.finished = False
        self.proxy = OrchestratorActiveRunnerProxy(self)
        runner.tool_executor = OrchestratorGateToolExecutor(config, self.state)
        runner.agent_hooks = _TurnHooks(self)
        self._activate(Phase.PLAN)

    def _activate(self, phase: Phase, *, summarize: bool = False) -> None:
        self.state.phase = phase
        self.state.handback_pending = self.state.interruption_pending = False
        self.state.handoff = None
        self.state.summarizing = summarize
        self.execution_invocations = 0
        self.runner.provider = self.providers[phase]
        self.runner.request_context_manager_config.max_context_tokens = _resolve_max_context_tokens(
            self.runner.provider, self.fallback_max_context_tokens
        )
        self.req.model = None
        self.req.func_tool = (
            None if summarize else filter_toolset_for_phase(self.original_tools, phase, self.config)
        )
        instruction = (
            (self.config.plan_prompt or prompts.PLAN)
            if phase == Phase.PLAN
            else (self.config.execution_prompt or prompts.EXECUTION)
        )
        self.req.system_prompt = f"{self.base_prompt}\n\n{instruction}".strip()
        messages = self.run_context.messages
        if messages and messages[0].role == "system":
            messages[0] = _protocol(self.req.system_prompt)
        else:
            messages.insert(0, _protocol(self.req.system_prompt))

    def _notice(self, template: str, **fields) -> None:
        self.run_context.messages.append(_protocol(template.format(**self.roles, **fields)))

    def _transition(self) -> None:
        state = self.state
        if state.handoff is not None:
            report = state.handoff
            self.handoffs += 1
            if state.phase == Phase.PLAN:
                self._activate(Phase.EXECUTION)
                self._notice(prompts.PLAN_HANDOFF, plan=report)
            else:
                self._activate(Phase.PLAN)
                self._notice(prompts.HANDBACK, reason=report)
        elif state.interruption_pending:
            self._notice(prompts.INTERRUPTION_REQUEST)
            state.interruption_pending = False
        elif (
            state.phase == Phase.EXECUTION
            and self.config.review_cadence
            and self.execution_invocations >= self.config.review_cadence
            and not state.handback_pending
        ):
            state.handback_pending = True
            self._notice(prompts.REVIEW_REQUEST, since=self.execution_invocations)

    def must_continue(self) -> bool:
        return bool(self.proxy.pending or self.state.handback_pending)

    def request_stop(self) -> None:
        self.runner.request_stop()

    def done(self) -> bool:
        return self.finished

    async def step(self):
        if self.finished:
            return
        if self.steps >= self.max_steps or self.handoffs >= MAX_ORCHESTRATOR_HANDOFFS:
            self._activate(Phase.PLAN, summarize=True)
            self._notice(self.runner.MAX_STEPS_REACHED_PROMPT)
        phase = self.state.phase
        self.steps += 1
        if phase == Phase.EXECUTION:
            self.execution_invocations += 1
        if phase not in self.phase_stats:
            self.phase_stats[phase] = AgentStats(start_time=time.time())
        self.runner.stats = self.phase_stats[phase]
        async for response in self.runner.step():
            if response.type in {"llm_result", "streaming_delta", "agent_stats"} and (
                phase == Phase.EXECUTION or self.must_continue()
            ):
                continue
            yield response

        final = self.runner.get_final_llm_resp()
        failed = self.runner.was_aborted() or (final is not None and final.role == "err")
        if failed or self.state.summarizing:
            self.finished = True
            self.proxy.drain(consume=False)
            return
        if phase == Phase.EXECUTION and self.runner.done():
            # 执行模型绝不能直接结束对话面向用户说话；强制收回并交回规划模型收口。
            if self.run_context.messages and self.run_context.messages[-1].role == "assistant":
                self.run_context.messages[-1]._no_save = True
            self.runner.final_llm_resp = None
            if self.state.handoff is None:
                text = (final.completion_text if final and final.completion_text else "").strip()
                self.state.handoff = text or "Execution finished without explicit handback."
        elif self.runner.done() and not self.must_continue():
            self.finished = True
            return
        if self.proxy.pending and phase == Phase.PLAN:
            # A newly arrived instruction takes precedence over a now-stale proposed plan.
            self.state.handoff = None
        self.proxy.drain(consume=True)
        self._transition()

    async def persist(self, conversation_manager, event) -> None:
        conv = self.req.conversation
        response = self.runner.get_final_llm_resp()
        aborted = self.runner.was_aborted()
        error = response is not None and response.role == "err"
        checkpoint_id = event.get_extra("llm_checkpoint_id")
        if (
            conv
            and (not event.is_stopped() or aborted)
            and (aborted or checkpoint_id or self.req.tool_calls_result or (response and not error))
        ):
            history = history_messages(self.run_context.messages, checkpoint_id)
            await conversation_manager.update_conversation(
                conv.user_id or event.unified_msg_origin,
                conv.cid,
                history=history,
                token_usage=response.usage.total if response and response.usage else None,
            )
        for phase, stats in self.phase_stats.items():
            provider = self.providers[phase]
            status = "completed"
            if phase == self.state.phase:
                status = "aborted" if aborted else "error" if error else "completed"
            try:
                await db_helper.insert_provider_stat(
                    umo=event.unified_msg_origin,
                    conversation_id=conv.cid if conv else None,
                    provider_id=provider.meta().id,
                    provider_model=provider.get_model(),
                    status=status,
                    stats=stats.to_dict(),
                    agent_type="internal",
                )
            except Exception:
                logger.warning("[maid] 编排模型用量记录失败", exc_info=True)
