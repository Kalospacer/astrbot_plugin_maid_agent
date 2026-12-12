"""RPC 方法实现与分发（对应 apiproxy 的 api-proxy.ts + fetch/handler.ts）。

方法表 = RpcMethodMap 的子集：session.* / agentPreset.* / settings.* / host.*。
响应经 rpc.server_response 包装（HTTP 200 业务错误）；SSE 流由 main.py 的
web api 处理器消费 StreamHub。
"""

from __future__ import annotations

import base64

from ..config import ConfigValidationError
from ..constants import DASHBOARD_UMO
from . import contracts as c
from ._log import logger
from .context_state import ContextState
from .history import derive_surface, history_page, visible_events
from .rpc import RpcError, bad_request, internal_error, session_not_found
from .store import new_session_id

SETTINGS_NS = "maid"

SETTINGS_KEYS = {
    "allowed_agent_names",
    "default_agent_name",
    "hide_native_tools",
    "native_tool_whitelist",
    "hide_transfer_tools",
    "include_raw_user_input",
    "show_maid_speech",
    "show_maid_tool_status",
    "log_raw_llm_io",
    "dispatch_prompt_template",
    "memory_agent_names",
    "max_workers",
    "dispatch_rules",
    "retention_days",
    "max_upload_mb",
    "session_idle_timeout_hours",
}
DECISION_PAGE_MAX = 100
DAY_MS = 86_400_000


class ApiProxy:
    def __init__(
        self,
        *,
        store,
        registry,
        config_holder,
    ):
        self.store = store
        self.registry = registry
        self.config_holder = config_holder
        self.methods = {
            "session.list": self.session_list,
            "session.search": self.session_search,
            "session.create": self.session_create,
            "session.history": self.session_history,
            "session.models": self.session_models,
            "session.selectModel": self.session_select_model,
            "session.rename": self.session_rename,
            "session.fork": self.session_fork,
            "session.delete": self.session_delete,
            "session.prompt": self.session_prompt,
            "session.attachment": self.session_attachment,
            "session.updateQueue": self.session_update_queue,
            "session.cancel": self.session_cancel,
            "session.decisions": self.session_decisions,
            "decision.list": self.decision_list,
            "agentPreset.list": self.preset_list,
            "agentPreset.select": self.preset_select,
            "settings.describe": self.settings_describe,
            "settings.update": self.settings_update,
            "settings.replace": self.settings_replace,
            "settings.mutate": self.settings_mutate,
            "host.describe": self.host_describe,
        }
        self._settings_revision = 1

    async def dispatch(self, method: str, payload: dict, rpc_id: str = ""):
        handler = self.methods.get(method)
        if handler is None:
            raise bad_request(f"未知方法: {method}")
        if rpc_id and method == "session.prompt":
            payload = {**payload, "_rpcId": rpc_id}
        return await handler(payload)


    def _require_session(self, session_id: str):
        if not isinstance(session_id, str) or not self.store.exists(session_id):
            raise session_not_found(session_id or "")
        return self.store.log(session_id)

    async def session_list(self, payload: dict) -> dict:
        items = []
        for sid in self.store.list_session_ids():
            try:
                driver = self.registry.drivers.get(sid)
                items.append(self.store.summary(sid, running=bool(driver and driver.running)))
            except Exception as exc:  # noqa: BLE001
                logger.warning("[maid] session 概要失败: %s err=%s", sid[:8], exc)
        items.sort(key=lambda item: item.get("updatedAt", 0), reverse=True)
        return {"items": items}

    async def session_search(self, payload: dict) -> dict:
        query = str(payload.get("query") or "").strip().lower()
        if not query:
            return {"items": [], "hasMore": False}
        umo_filter = str(payload.get("umo") or "").strip()
        items = []
        for sid in self.store.list_session_ids():
            log = self.store.log(sid)
            if umo_filter and str(log.load_meta().get("umo") or "") != umo_filter:
                continue
            best = ""
            for event in derive_surface(log.read_events()):
                data = event.get("data", {})
                blocks = data.get("content") or data.get("message", {}).get("content") or []
                text = "".join(
                    block.get("text", "")
                    for block in blocks
                    if block.get("type") == "text"
                )
                if query in text.lower():
                    idx = text.lower().find(query)
                    start = max(0, idx - 30)
                    best = text[start : idx + len(query) + 50]
                    break
            if best:
                items.append({"sessionId": sid, "snippet": best})
            if len(items) >= 20:
                break
        return {"items": items, "hasMore": False}

    def _ensure_preset_allowed(self, preset: str) -> None:
        if preset not in getattr(self.registry.config, "allowed_agent_names", ()):
            raise RpcError(
                "agent-preset-not-allowed",
                f"Agent 不在允许列表: {preset}",
                {"agentPreset": preset},
            )

    def _provider_exists(self, provider_id: str) -> bool | None:
        """Check whether `provider_id` is currently registered on host context.

        Returns None only when a minimal test stub exposes neither lookup API.
        """
        ctx = self.registry.context
        getter = getattr(ctx, "get_provider_by_id", None)
        if callable(getter):
            return getter(provider_id) is not None
        all_fn = getattr(ctx, "get_all_providers", None)
        if callable(all_fn):
            return any(p.meta().id == provider_id for p in all_fn())
        return None

    async def _validate_worker_preset(
        self,
        preset: str,
        *,
        available: list[str] | None = None,
        session_id: str | None = None,
        session_override: str = "",
    ) -> str:
        """Validate `preset` against its exact runnable worker/persona without fallback."""
        from ..astrbot_compat import (
            WorkerConfigError,
            WorkerNotFoundError,
            resolve_worker,
        )

        not_found_data: dict = {"agentPreset": preset}
        if available is not None:
            not_found_data["available"] = available
        invalid_data: dict = {"agentPreset": preset}
        if session_id is not None:
            invalid_data["sessionId"] = session_id

        try:
            worker, resolved_name = await resolve_worker(
                self.registry.context,
                preset,
                fallback_agent_name=None,
            )
        except WorkerNotFoundError as exc:
            raise RpcError("agent-preset-not-found", str(exc), not_found_data) from exc
        except WorkerConfigError as exc:
            raise RpcError("agent-preset-invalid", str(exc), invalid_data) from exc

        if resolved_name.strip() != preset.strip():
            raise RpcError(
                "agent-preset-not-found",
                f"未知的 agent 组合: {preset}",
                not_found_data,
            )

        worker_provider = str(worker.provider_id or "").strip()
        if worker_provider:
            override = session_override.strip()
            has_valid_override = bool(override) and self._provider_exists(override) is True
            if not has_valid_override and self._provider_exists(worker_provider) is False:
                raise RpcError(
                    "agent-preset-invalid",
                    f"未找到子 agent provider: {worker_provider}",
                    invalid_data,
                )
        return resolved_name.strip()

    async def session_create(self, payload: dict) -> dict:
        preset = str(payload.get("agentPreset") or "").strip()
        if not preset:
            raise RpcError("agent-preset-required", "控制台任务必须显式选择 Agent。", {})
        self._ensure_preset_allowed(preset)
        await self._validate_worker_preset(preset)
        # Recheck allowlist after awaiting worker/persona resolution so concurrent settings updates apply.
        self._ensure_preset_allowed(preset)
        umo = DASHBOARD_UMO
        sender_id = "dashboard"
        session_id = new_session_id()
        log = self.store.create_session(
            session_id=session_id,
            agent_preset=preset,
            meta={
                "umo": umo,
                "senderId": sender_id,
                "agentName": preset,
                "agentId": session_id,
                "sourceKind": "dashboard",
                "notify": False,
            },
        )
        driver = self.registry.attach(str(log.session_id))
        driver.umo, driver.agent_name, driver.sender_id = umo, preset, sender_id
        self.registry.publish_host_frame(
            c.frame_host_session_added(
                log.session_id,
                True,
                agentPreset=preset,
                sourceKind="dashboard",
            )
        )
        return {"sessionId": log.session_id, "agentPreset": preset}

    async def session_history(self, payload: dict) -> dict:
        session_id = str(payload.get("sessionId") or "")
        log = self._require_session(session_id)
        events = log.read_events()
        before_seq = payload.get("beforeSeq")
        before_seq = int(before_seq) if isinstance(before_seq, int) else None
        max_messages = payload.get("maxMessages")
        max_messages = int(max_messages) if isinstance(max_messages, int) and max_messages > 0 else 30
        page = history_page(events, before_seq=before_seq, max_messages=max_messages)

        from . import tools_view as tv

        entries = []
        call_args: dict[str, tuple[str, str]] = {}
        for event in page["events"]:
            entry: dict = {"event": event}
            etype = event.get("type")
            data = event.get("data", {})
            if etype == "tool/call":
                call_args[data.get("callId")] = (data.get("name", ""), data.get("arguments", ""))
                view = tv.present_call(data.get("name", ""), data.get("arguments", ""))
                if view:
                    entry["view"] = c.tool_event_view_call(view)
            elif etype == "tool/result":
                block = (data.get("message", {}).get("content") or [{}])[0] if data.get("message", {}).get("content") else {}
                result_content = block.get("content", []) if isinstance(block, dict) else []
                text = "".join(
                    part.get("text", "")
                    for part in result_content
                    if isinstance(part, dict) and part.get("type") == "text"
                )
                name, arguments = call_args.get(data.get("message", {}).get("source", {}).get("callId", ""), ("", None))
                view = tv.present_result(data.get("error", {}).get("name") or name, text, arguments)
                if view:
                    entry["view"] = c.tool_event_view_result(view)
            entries.append(entry)

        result: dict = {"events": entries, "hasMore": page["has_more"]}
        if before_seq is None:
            result["projections"] = self.store.projections.compute(session_id, events)
        return result

    async def session_models(self, payload: dict) -> dict:
        session_id = str(payload.get("sessionId") or "")

        def _session_state(log_obj) -> tuple[str, str, str]:
            meta = log_obj.load_meta()
            driver = self.registry.drivers.get(session_id)
            agent_name = (driver.agent_name if driver else "") or str(meta.get("agentName") or "")
            override = str(meta.get("providerId") or "").strip()
            umo = str(meta.get("umo") or DASHBOARD_UMO)
            return agent_name, override, umo

        override = ""
        effective = ""
        for _ in range(4):
            log = self._require_session(session_id)
            agent_name, override, umo = _session_state(log)
            if override:
                effective = override
                break

            handoff_provider = ""
            try:
                worker, _ = await self.registry.resolve_worker(agent_name)
                handoff_provider = str(worker.provider_id or "")
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "[maid] 解析会话 agent 失败: session=%s agent=%s err=%s",
                    session_id[:8],
                    agent_name,
                    exc,
                )

            # Re-verify session existence, override, and worker after awaiting so concurrent
            # deletion, session.selectModel, or agentPreset.select cannot return stale state.
            log = self._require_session(session_id)
            latest_agent, override, umo = _session_state(log)
            if override:
                effective = override
                break
            if latest_agent != agent_name:
                continue
            if handoff_provider:
                effective = handoff_provider
                break

            default_provider = await self.registry.context.get_current_chat_provider_id(umo)
            log = self._require_session(session_id)
            latest_agent, override, _ = _session_state(log)
            if override:
                effective = override
                break
            if latest_agent != agent_name:
                continue
            effective = default_provider
            break

        providers = []
        current_model = ""
        for provider in self.registry.context.get_all_providers():
            pmeta = provider.meta()
            providers.append({"id": pmeta.id, "model": pmeta.model or "", "type": pmeta.type})
            if pmeta.id == effective:
                current_model = pmeta.model or ""
        return {
            "current": {"provider": effective, "model": current_model, "override": bool(override)},
            "providers": providers,
        }

    async def session_select_model(self, payload: dict) -> dict:
        session_id = str(payload.get("sessionId") or "")
        log = self._require_session(session_id)
        provider_id = str(payload.get("provider") or "").strip()
        if provider_id:
            chat_provider_ids = {
                p.meta().id for p in self.registry.context.get_all_providers()
            }
            if provider_id not in chat_provider_ids:
                raise RpcError(
                    "provider-not-found",
                    f"未找到聊天 provider: {provider_id}",
                    {"sessionId": session_id},
                )
        log.update_meta(providerId=provider_id)
        driver = self.registry.drivers.get(session_id)
        if driver is not None:
            driver.provider_id = provider_id
        model = ""
        if provider_id:
            provider = self.registry.context.get_provider_by_id(provider_id)
            model = str(provider.meta().model or "") if provider is not None else ""
        return {"selected": {"provider": provider_id, "model": model}}

    async def session_rename(self, payload: dict) -> dict:
        session_id = str(payload.get("sessionId") or "")
        log = self._require_session(session_id)
        title = " ".join(str(payload.get("title") or "").split())
        if not title:
            raise RpcError("title-invalid", "标题规范化后为空。", {"sessionId": session_id})
        driver = self.registry.driver(session_id)
        if driver is None:
            event = log.append("session/title", {"title": title, "source": {"kind": "user"}})
            self.registry.publish_event_frame(session_id, event)
            self.registry.push_projection_changes(session_id)
        else:
            driver.append_title(title, "user")
        log.update_meta(pinnedTitle=title)
        return {"title": title, "seq": self.store.log(session_id).last_seq}

    async def session_delete(self, payload: dict) -> dict:
        session_id = str(payload.get("sessionId") or "")
        self._require_session(session_id)
        await self.registry.delete_session(session_id)
        self.registry.publish_host_frame(c.frame_host_session_removed(session_id))
        return {"deleted": True}

    async def session_fork(self, payload: dict) -> dict:
        session_id = str(payload.get("sessionId") or "")
        log = self._require_session(session_id)
        driver = self.registry.driver(session_id)
        events = visible_events(log.read_events())
        at_seq = payload.get("atSeq")
        at_seq = int(at_seq) if isinstance(at_seq, int) else None

        if at_seq is not None:
            boundary = None
            turn_open = False
            for event in events:
                if event.get("type") == "turn/start":
                    turn_open = True
                if event["seq"] >= at_seq and event.get("type") == "turn/end":
                    boundary = event["seq"]
                    turn_open = False
                    break
            if boundary is None and turn_open:
                raise RpcError("fork-unavailable", "目标 turn 仍在进行中。", {"sessionId": session_id})
            if boundary is not None:
                events = [e for e in events if e["seq"] <= boundary]
        else:
            last_end = None
            for event in events:
                if event.get("type") == "turn/end":
                    last_end = event["seq"]
            if last_end is not None:
                events = [e for e in events if e["seq"] <= last_end]

        last_completed = next((e for e in reversed(events) if e.get("type") == "turn/end"), None)
        if last_completed is None:
            raise RpcError("fork-unavailable", "没有已完成的轮次可供分支。", {"sessionId": session_id})
        context_state = ContextState(log.db, session_id)
        turn = int(last_completed["data"]["turn"])
        if not context_state.has_checkpoint(turn) and driver is not None and not driver.busy and turn == driver._count_turns():
            # 仅最新终态能使用当前持久化消息，不能把后续轮次混入历史 Fork。
            context_state.checkpoint(turn)
        try:
            seed_context = context_state.fork_state(turn)
        except ValueError as exc:
            raise RpcError("fork-unavailable", str(exc), {"sessionId": session_id}) from exc

        header = log.load_header() or {}
        meta = log.load_meta()
        child = self.store.create_session(
            parent_session=session_id,
            agent_preset=header.get("agentPreset"),
            seed_events=events,
            meta={
                "umo": meta.get("umo") or DASHBOARD_UMO,
                "senderId": meta.get("senderId") or "dashboard",
                "identity": meta.get("identity", {}),
                "providerId": meta.get("providerId", ""),
                "sourceKind": "dashboard",
                "notify": False,
                "agentName": meta.get("agentName", ""),
            },
        )
        child_context = ContextState(child.db, child.session_id)
        child_context.seed(seed_context)
        child_context.checkpoint(sum(1 for e in events if e.get("type") == "turn/start"))
        from shutil import copytree

        parent_attachments = self.store.attachments_dir / session_id
        if parent_attachments.exists():
            copytree(parent_attachments, self.store.attachments_dir / child.session_id)
        driver = self.registry.attach(child.session_id)
        self.registry.publish_host_frame(
            c.frame_host_session_added(child.session_id, True, parentSessionId=session_id, agentPreset=header.get("agentPreset"))
        )
        return {"sessionId": child.session_id}

    async def session_prompt(self, payload: dict) -> dict:
        session_id = str(payload.get("sessionId") or "")
        self._require_session(session_id)
        driver = self.registry.attach(session_id)
        mode = str(payload.get("mode") or "queue")
        content = payload.get("content") or []
        if not isinstance(content, list) or not content:
            raise bad_request("content 不能为空。")

        blocks: list[dict] = []
        for part in content:
            ptype = part.get("type")
            if ptype == "text":
                text = str(part.get("text") or "")
                if text:
                    blocks.append(c.text_block(text))
            elif ptype == "image":
                try:
                    ref = self.store.save_attachment(
                        session_id,
                        str(part.get("mediaType") or ""),
                        str(part.get("data") or ""),
                        part.get("name"),
                    )
                except ValueError as exc:
                    raise RpcError("attachment-error", str(exc), {"reason": str(exc)}) from exc
                blocks.append(c.image_block(ref))
            elif ptype == "file":
                ref = part.get("attachment")
                if not isinstance(ref, dict):
                    raise RpcError("attachment-error", "文件附件格式无效。", {})
                attachment_id = str(ref.get("attachmentId") or "")
                try:
                    saved, _ = self.store.load_attachment(session_id, attachment_id)
                except (FileNotFoundError, ValueError) as exc:
                    raise RpcError("attachment-error", "文件附件不存在。", {"reason": "missing"}) from exc
                blocks.append(c.file_block(saved))

        if not blocks:
            raise bad_request("content 没有可发送的块。")

        if mode == "steer" and driver.steer("".join(b.get("text", "") for b in blocks if b.get("type") == "text")):
            return {"accepted": True}

        # 控制台是用户本人在用，不计入 max_workers，也不排队。
        rpc_id = str(payload.get("_rpcId") or "")
        message = (
            c.user_rpc_message(blocks, rpc_id, payload.get("clientTimeZone"))
            if rpc_id
            else c.user_message(blocks)
        )
        driver.enqueue(message)
        return {"accepted": True}

    async def session_attachment(self, payload: dict) -> dict:
        session_id = str(payload.get("sessionId") or "")
        attachment_id = str(payload.get("attachmentId") or "")
        log = self._require_session(session_id)
        referenced = any(
            block.get("type") in {"image", "file"}
            and (block.get("attachment") or {}).get("attachmentId") == attachment_id
            for event in log.read_events()
            if event.get("type") == "user/message"
            for block in event.get("data", {}).get("content", [])
        )
        if not referenced:
            raise RpcError("attachment-error", "会话未引用该附件。", {"reason": "not-referenced"})
        try:
            ref, raw = self.store.load_attachment(session_id, attachment_id)
        except FileNotFoundError as exc:
            raise RpcError("attachment-error", "附件不存在。", {"reason": "missing"}) from exc
        return {"attachment": ref, "data": base64.b64encode(raw).decode("ascii")}

    async def session_update_queue(self, payload: dict) -> dict:
        session_id = str(payload.get("sessionId") or "")
        self._require_session(session_id)
        driver = self.registry.attach(session_id)
        driver.update_queue_item(str(payload.get("itemId") or ""), payload.get("action") or {})
        return {"accepted": True}

    async def session_cancel(self, payload: dict) -> dict:
        session_id = str(payload.get("sessionId") or "")
        self._require_session(session_id)
        driver = self.registry.driver(session_id)
        if driver is None:
            return {"accepted": True}
        task_id = driver.active_task_id()
        if task_id:
            self.registry.stop_task(self.registry.tasks.get(task_id))
        else:
            driver.request_stop()
        return {"accepted": True}

    def _decision_view(self, decision: dict) -> dict:
        """判断记录加上任务名与规则名，供判断页与会话视图显示。"""
        view = dict(decision)
        if decision["taskId"]:
            try:
                task = self.registry.tasks.get(decision["taskId"])
            except ValueError:
                task = None
            if task is not None:
                view["taskDescription"] = task["description"]
                view["sessionId"] = task["sessionId"]
        names = {rule.id: rule.name for rule in self.registry.config.dispatch_rules}
        view["matchedNames"] = [names.get(rule_id, rule_id) for rule_id in decision["matched"]]
        return view

    async def decision_list(self, payload: dict) -> dict:
        kinds = [str(kind) for kind in payload.get("kinds") or [] if isinstance(kind, str)]
        offset = payload.get("offset")
        offset = offset if isinstance(offset, int) and offset >= 0 else 0
        limit = payload.get("limit")
        limit = min(limit, DECISION_PAGE_MAX) if isinstance(limit, int) and limit > 0 else 30
        since = c.now_ms() - DAY_MS if payload.get("window") == "24h" else 0
        items, more = self.registry.decisions.page(kinds=kinds, since=since, offset=offset, limit=limit)
        return {"items": [self._decision_view(item) for item in items], "nextOffset": offset + limit if more else None}

    async def session_decisions(self, payload: dict) -> dict:
        """会话所属任务的全部判断记录。"""
        log = self._require_session(str(payload.get("sessionId") or ""))
        task_ids = self.registry.tasks.ids_for_session(log.session_id)
        decisions = [item for task_id in task_ids for item in self.registry.decisions.for_task(task_id)]
        decisions.sort(key=lambda item: item["at"])
        return {"items": [self._decision_view(item) for item in decisions]}


    async def _discover_preset_names(self) -> tuple[list[str], list[str]]:
        from ..astrbot_compat import discover_worker_names

        try:
            all_names, valid_names = await discover_worker_names(self.registry.context)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[maid] 读取 subagent 列表失败: %s", exc)
            raise internal_error(f"读取 subagent 列表失败: {exc}") from exc
        allowed = set(getattr(self.registry.config, "allowed_agent_names", ()))
        return (
            [name for name in sorted(all_names) if name in allowed],
            [name for name in sorted(valid_names) if name in allowed],
        )

    async def _preset_entries(self) -> list[dict]:
        _, valid_allowed = await self._discover_preset_names()
        return [
            {"id": name, "trust": "system", "name": name}
            for name in valid_allowed
        ]

    async def preset_list(self, payload: dict) -> dict:
        return {"presets": await self._preset_entries(), "authorable": False, "hasDocument": False}

    async def preset_select(self, payload: dict) -> dict:
        session_id = str(payload.get("sessionId") or "")
        preset = str(payload.get("agentPreset") or "").strip()
        log = self._require_session(session_id)

        def _ensure_session_unlocked() -> None:
            if any(e.get("type") == "turn/start" for e in log.read_events()):
                raise RpcError(
                    "agent-preset-locked",
                    "会话已开始对话，不能更换 agent 组合。",
                    {"sessionId": session_id, "agentPreset": preset},
                )

        _ensure_session_unlocked()
        all_allowed, valid_allowed = await self._discover_preset_names()
        if not preset or preset not in set(all_allowed):
            raise RpcError(
                "agent-preset-not-found",
                f"未知的 agent 组合: {preset}",
                {"agentPreset": preset, "available": valid_allowed},
            )
        session_override = str(log.load_meta().get("providerId") or "").strip()
        await self._validate_worker_preset(
            preset,
            session_id=session_id,
            session_override=session_override,
        )
        # Recheck session existence, lock state, and allowlist after awaiting
        # store.list() / resolve_worker(), so concurrent delete / prompt / settings updates cannot race.
        log = self._require_session(session_id)
        _ensure_session_unlocked()
        self._ensure_preset_allowed(preset)
        log.update_meta(agentName=preset)
        header = log.load_header() or {}
        header["agentPreset"] = preset
        log.save_header(header)
        driver = self.registry.driver(session_id)
        if driver is not None:
            driver.agent_name = preset
        return {"agentPreset": preset}


    def _settings_view(self) -> dict:
        value = self.config_holder.get_config()
        return {
            "ns": SETTINGS_NS,
            "schema": self.config_holder.settings_schema(),
            "value": value,
            "applies": "live",
            "secrets": [],
            "revision": self._settings_revision,
        }

    async def settings_describe(self, payload: dict) -> dict:
        return {
            "writable": True,
            "hasDocument": False,
            "namespaces": [self._settings_view()],
        }

    def _apply_settings_patch(self, payload: dict) -> dict:
        ns = str(payload.get("ns") or "")
        if ns != SETTINGS_NS:
            raise RpcError("settings-rejected", f"未知配置命名空间: {ns}", {"ns": ns})
        patch = payload.get("patch")
        if not isinstance(patch, dict):
            raise RpcError("settings-rejected", "patch 必须是对象。", {"ns": ns})
        unknown = [key for key in patch if key not in SETTINGS_KEYS]
        if unknown:
            raise RpcError("settings-rejected", f"未知配置键: {','.join(unknown)}", {"ns": ns})
        try:
            self.config_holder.save_config(patch)
        except ConfigValidationError as exc:
            raise RpcError("settings-rejected", "配置验证失败。", {"errors": exc.errors}) from exc
        self._settings_revision += 1
        return self._settings_view()

    async def settings_update(self, payload: dict) -> dict:
        return self._apply_settings_patch(payload)

    async def settings_replace(self, payload: dict) -> dict:
        ns = str(payload.get("ns") or "")
        if ns != SETTINGS_NS:
            raise RpcError("settings-rejected", f"未知配置命名空间: {ns}", {"ns": ns})
        section = payload.get("section")
        if not isinstance(section, dict):
            raise RpcError("settings-rejected", "section 必须是对象。", {"ns": ns})
        return self._apply_settings_patch({"ns": ns, "patch": section})

    async def settings_mutate(self, payload: dict) -> dict:
        ns = str(payload.get("ns") or "")
        patch: dict = {}
        for op in payload.get("ops") or []:
            if not isinstance(op, dict) or op.get("op") != "set":
                continue
            path = op.get("path") or []
            if not path:
                continue
            key = str(path[0])
            if key in SETTINGS_KEYS:
                patch[key] = op.get("value")
        return self._apply_settings_patch({"ns": ns, "patch": patch})


    async def host_describe(self, payload: dict) -> dict:
        return {
            "version": self.config_holder.version(),
            "cwd": str(self.store.root),
            "attachedSessions": self.registry.running_count(),
            "canOpenPath": False,
        }
