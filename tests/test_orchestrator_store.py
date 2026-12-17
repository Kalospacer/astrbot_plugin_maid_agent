import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from astrbot_plugin_maid_agent.config import ConfigValidationError, load_maid_mode_config
from astrbot_plugin_maid_agent.harness.api import ApiProxy
from astrbot_plugin_maid_agent.harness.db import Database
from astrbot_plugin_maid_agent.harness.rpc import RpcError
from astrbot_plugin_maid_agent.orchestrator.store import (
    OrchestratorOverride,
    OrchestratorOverrideStore,
    resolve_effective_orchestrator_config,
)


@pytest.mark.parametrize("value", [True, -1, "1"])
def test_cadence(value):
    with pytest.raises(ConfigValidationError):
        load_maid_mode_config({"orchestrator_review_cadence": value})


def test_upgrade(tmp_path):
    path = tmp_path / "maid.db"
    con = sqlite3.connect(path)
    con.executescript(
        "PRAGMA user_version=1; CREATE TABLE chat_states(umo TEXT); INSERT INTO chat_states VALUES('old');"
    )
    con.close()
    db = Database(path)
    assert db.execute("PRAGMA user_version").fetchone()[0] == 2
    assert db.execute("SELECT umo FROM chat_states").fetchone()[0] == "old"
    db.close()
    db = Database(path)
    store = OrchestratorOverrideStore(db)
    cfg = load_maid_mode_config(
        {
            "orchestrator_enabled": True,
            "orchestrator_planner_provider_id": "ignored-legacy",
            "orchestrator_executor_provider_id": "",
            "orchestrator_plan_tools": [],
        }
    )
    assert not resolve_effective_orchestrator_config(cfg, None).active
    store.set("old", OrchestratorOverride(executor_provider_id=" b ", review_cadence=0))
    result = resolve_effective_orchestrator_config(cfg, store.get("old"))
    assert (
        result.active
        and result.executor_provider_id == "b"
        and not result.plan_tools
        and not result.exec_tools
        and result.review_cadence == 0
    )
    # 兼容老表 JSON 中可能残留的 planner_provider_id 字段
    db.execute(
        "UPDATE orchestrator_overrides SET value=? WHERE umo='old'",
        ('{"enabled": true, "planner_provider_id": "old_p", "executor_provider_id": "b", "review_cadence": 0}',),
    )
    assert store.get("old") == OrchestratorOverride(enabled=True, executor_provider_id="b", review_cadence=0)
    store.clear("old")
    assert not store.list_all()
    db.close()


@pytest.mark.asyncio
async def test_rpc_overrides_preserve_false_zero_and_inheritance(tmp_path):
    db = Database(tmp_path / "rpc.db")
    store = OrchestratorOverrideStore(db)
    manager = SimpleNamespace(
        get_filtered_conversations=AsyncMock(return_value=([SimpleNamespace(user_id="chat")], 1))
    )
    context = SimpleNamespace(
        conversation_manager=manager,
        get_all_providers=lambda: [SimpleNamespace(meta=lambda: SimpleNamespace(id="planner"))],
    )
    api = ApiProxy(
        store=None,
        registry=None,
        config_holder=None,
        orchestrator_store=store,
        plugin_context=context,
    )
    try:
        await api.dispatch(
            "orchestrator.overrides.set", {"umo": "one", "enabled": False, "review_cadence": 0}
        )
        await api.dispatch(
            "orchestrator.overrides.set", {"umo": "one", "executor_provider_id": "e"}
        )
        assert store.get("one") == OrchestratorOverride(
            enabled=False, review_cadence=0, executor_provider_id="e"
        )
        listed = await api.dispatch("orchestrator.overrides.list", {})
        assert listed["overrides"] == [
            {
                "umo": "one",
                "enabled": False,
                "executor_provider_id": "e",
                "review_cadence": 0,
            }
        ]
        assert await api.dispatch("orchestrator.providers", {}) == {
            "providers": ["planner"],
            "umos": ["chat", "one"],
        }
        manager.get_filtered_conversations.assert_awaited_once_with(
            page=1, page_size=200, include_history=False
        )
        for bad in (
            {"enabled": 0},
            {"review_cadence": False},
            {"executor_provider_id": 4},
            {"other": 1},
        ):
            with pytest.raises(RpcError):
                await api.dispatch("orchestrator.overrides.set", {"umo": "one", **bad})
        await api.dispatch("orchestrator.overrides.set", {"umo": "one", "enabled": None})
        assert store.get("one").enabled is None
        await api.dispatch("orchestrator.overrides.clear", {"umo": "one"})
        assert not store.list_all()
    finally:
        db.close()
