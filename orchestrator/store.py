"""Per-conversation overrides. A null field inherits the current global value."""

from __future__ import annotations

from dataclasses import asdict, dataclass

from ..config import MaidModeConfig
from ..harness.contracts import now_ms
from ..harness.db import Database, dump, load


@dataclass(frozen=True, slots=True)
class OrchestratorOverride:
    enabled: bool | None = None
    executor_provider_id: str | None = None
    review_cadence: int | None = None

    def __post_init__(self) -> None:
        if self.enabled is not None and not isinstance(self.enabled, bool):
            raise ValueError("enabled 必须是布尔值或 null。")
        value = self.review_cadence
        if value is not None and (type(value) is not int or value < 0):
            raise ValueError("评审间隔必须是非负整数或 null。")
        if self.executor_provider_id is not None:
            if not isinstance(self.executor_provider_id, str) or not self.executor_provider_id.strip():
                raise ValueError("请指定有效的提供商 ID，或用 null 继承全局配置。")
            object.__setattr__(self, "executor_provider_id", self.executor_provider_id.strip())


_OVERRIDE_FIELDS = frozenset({"enabled", "executor_provider_id", "review_cadence"})


def _load_override(raw: str) -> OrchestratorOverride:
    data = load(raw)
    if not isinstance(data, dict):
        return OrchestratorOverride()
    return OrchestratorOverride(**{k: v for k, v in data.items() if k in _OVERRIDE_FIELDS})


@dataclass(frozen=True, slots=True)
class EffectiveOrchestratorConfig:
    enabled: bool
    executor_provider_id: str
    review_cadence: int
    plan_tools: tuple[str, ...]
    exec_tools: tuple[str, ...]
    plan_prompt: str = ""
    execution_prompt: str = ""

    @property
    def active(self) -> bool:
        return bool(self.enabled and self.executor_provider_id)


def resolve_effective_orchestrator_config(
    global_cfg: MaidModeConfig, override: OrchestratorOverride | None
) -> EffectiveOrchestratorConfig:
    local = override or OrchestratorOverride()
    return EffectiveOrchestratorConfig(
        enabled=global_cfg.orchestrator_enabled if local.enabled is None else local.enabled,
        executor_provider_id=local.executor_provider_id
        or global_cfg.orchestrator_executor_provider_id,
        review_cadence=(
            global_cfg.orchestrator_review_cadence
            if local.review_cadence is None
            else local.review_cadence
        ),
        plan_tools=global_cfg.orchestrator_plan_tools,
        exec_tools=global_cfg.orchestrator_exec_tools,
        plan_prompt=global_cfg.orchestrator_plan_prompt,
        execution_prompt=global_cfg.orchestrator_execution_prompt,
    )


def provider_ids(context) -> list[str]:
    return sorted({p.meta().id for p in context.get_all_providers()}) if context else []


class OrchestratorOverrideStore:
    def __init__(self, db: Database):
        self.db = db

    @staticmethod
    def _key(umo: str) -> str:
        if not isinstance(umo, str) or not umo.strip():
            raise ValueError("请指定会话 UMO。")
        return umo.strip()

    def get(self, umo: str) -> OrchestratorOverride | None:
        row = self.db.execute(
            "SELECT value FROM orchestrator_overrides WHERE umo=?", (self._key(umo),)
        ).fetchone()
        return _load_override(row[0]) if row else None

    def set(self, umo: str, override: OrchestratorOverride) -> None:
        if override == OrchestratorOverride():
            self.clear(umo)
            return
        self.db.execute(
            "INSERT INTO orchestrator_overrides(umo,value,updated_at) VALUES(?,?,?) "
            "ON CONFLICT(umo) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
            (self._key(umo), dump(asdict(override)), now_ms()),
        )

    def clear(self, umo: str) -> None:
        self.db.execute("DELETE FROM orchestrator_overrides WHERE umo=?", (self._key(umo),))

    def list_all(self) -> dict[str, OrchestratorOverride]:
        return {
            key: _load_override(value)
            for key, value in self.db.execute(
                "SELECT umo,value FROM orchestrator_overrides ORDER BY umo"
            )
        }

    def known_umos(self) -> set[str]:
        rows = self.db.execute(
            "SELECT umo FROM chat_states UNION SELECT umo FROM orchestrator_overrides "
            "UNION SELECT json_extract(meta, '$.umo') FROM sessions"
        )
        return {umo for (umo,) in rows if umo}
