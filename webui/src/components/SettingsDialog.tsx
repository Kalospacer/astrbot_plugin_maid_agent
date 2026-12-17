import { useEffect, useId, useRef, useState } from "react";

import { Button, Input } from "@/ui/primitives";
import {
  IconCloseOutline16,
  IconDataOutline16,
  IconSettingsOutline16,
  IconThinkOutline16,
} from "@/ui/primitives/icons";
import { useApp } from "@/hooks";
import * as app from "@/store/app";
import type { OrchestratorOptions, OrchestratorOverride, SettingsFieldSchema, SettingsNamespaceView } from "@/types";
import css from "./SettingsDialog.module.css";

type SectionId = "general" | "overrides" | "about";

const SECTIONS: { id: SectionId; label: string }[] = [
  { id: "general", label: "通用" },
  { id: "overrides", label: "会话覆盖" },
  { id: "about", label: "关于" },
];

function navIcon(id: SectionId) {
  if (id === "overrides") return <IconThinkOutline16 size={16} />;
  if (id === "about") return <IconDataOutline16 size={16} />;
  return <IconSettingsOutline16 size={16} />;
}

interface DispatchRuleDraft {
  __template_key: "rule";
  id: string;
  name: string;
  enabled: boolean;
  instruction: string;
}

function createDispatchRule(source?: DispatchRuleDraft): DispatchRuleDraft {
  // AstrBot 可通过普通 HTTP 访问；getRandomValues 不要求 HTTPS，randomUUID 则要求。
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
  return {
    __template_key: "rule",
    id: `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`,
    name: source ? `${source.name}（副本）` : "",
    enabled: source?.enabled ?? true,
    instruction: source?.instruction ?? "",
  };
}

/** 输入分隔符时暂存原文，失焦后再按列表格式展示。 */
function ListInput(props: {
  id?: string;
  hintId?: string;
  values: string[];
  onChange: (values: string[]) => void;
}) {
  const [text, setText] = useState<string | null>(null);
  return (
    <Input
      id={props.id}
      value={text ?? props.values.join(", ")}
      aria-describedby={props.hintId}
      placeholder={props.id ? "逗号分隔" : "也可手动输入工具名（逗号分隔）"}
      onBlur={() => setText(null)}
      onChange={(e) => {
        setText(e.target.value);
        props.onChange(e.target.value.split(/[,，]/).map((s) => s.trim()).filter(Boolean));
      }}
    />
  );
}

const PROVIDER_FIELDS = [
  ["planner_provider_id", "规划模型"],
  ["executor_provider_id", "执行模型"],
] as const;

function ProviderSelect(props: {
  id: string;
  hintId?: string;
  options: string[];
  value: string;
  empty: string;
  onChange: (id: string) => void;
}) {
  return (
    <select
      id={props.id}
      className={css.select}
      value={props.value}
      aria-describedby={props.hintId}
      onChange={(e) => props.onChange(e.target.value)}
    >
      <option value="">{props.empty}</option>
      {props.value && !props.options.includes(props.value) && (
        <option value={props.value} disabled>{props.value}（不在当前列表）</option>
      )}
      {props.options.filter(Boolean).map((id) => <option key={id} value={id}>{id}</option>)}
    </select>
  );
}

function OrchestratorOverrides({ settings }: { settings: SettingsNamespaceView }) {
  const [options, setOptions] = useState<OrchestratorOptions>({ providers: [], umos: [] });
  const [rows, setRows] = useState<OrchestratorOverride[] | null>(null);
  const [umo, setUmo] = useState("");
  const [draft, setDraft] = useState<OrchestratorOverride | null>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [optionsError, setOptionsError] = useState("");
  const listId = useId();
  const editor = useRef<HTMLFormElement>(null);

  useEffect(() => {
    app.listOrchestratorOverrides().then(setRows).catch((exc) => setError(exc.message));
    app.getOrchestratorOptions().then(setOptions).catch((exc) => setOptionsError(exc.message));
  }, []);

  const global = settings.value;
  const key = umo.trim();
  const saved = rows?.find((row) => row.umo === key);
  const value = draft ?? saved ?? {
    umo: key,
    enabled: null,
    planner_provider_id: null,
    executor_provider_id: null,
    review_cadence: null,
  };
  const inherited = value.enabled === null && value.review_cadence === null
    && value.planner_provider_id === null && value.executor_provider_id === null;
  const providerIds = options.providers.length ? options.providers
    : settings.schema.properties?.orchestrator_planner_provider_id?.options ?? [];
  const planner = value.planner_provider_id ?? global.orchestrator_planner_provider_id;
  const executor = value.executor_provider_id ?? global.orchestrator_executor_provider_id;

  function selectUmo(next: string) {
    setUmo(next);
    if (next.trim() !== key) setDraft(null);
    setNotice("");
    setError("");
  }

  async function save(clear: boolean) {
    if (!rows || !key || saving || (!clear && (inherited || !draft))) return;
    setSaving(true);
    setError("");
    setNotice("");
    try {
      let updated: OrchestratorOverride | null = null;
      if (clear) await app.clearOrchestratorOverride(key);
      else updated = await app.setOrchestratorOverride(value);
      const otherRows = rows.filter((row) => row.umo !== key);
      setRows(updated ? [updated, ...otherRows] : otherRows);
      setDraft(null);
      setNotice(updated ? "已保存该会话的覆盖。" : "已清除覆盖，该会话将继承全局设置。");
    } catch (exc) {
      setError(exc instanceof Error ? exc.message : String(exc));
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className={css.form}>
      <div className={css.field}>
        <span className={css.label}>主对话双模型编排 · 会话覆盖</span>
        <span className={css.hint}>仅对指定会话生效。留空的项继承已保存的全局设置；工具范围始终使用全局设置。</span>
      </div>
      {optionsError && <span className={css.hint}>无法列出会话和模型，请手填 UMO。{optionsError}</span>}
      {error && <div className="error-text" role="alert">{error}</div>}
      {!rows && !error && <span className={css.hint}>正在读取会话覆盖…</span>}
      {rows && (
        <>
          <form ref={editor} className={css.form} onSubmit={(e) => { e.preventDefault(); void save(false); }}>
            <label className={css.field}>
              <span className={css.label}>会话标识（UMO）</span>
              <Input
                list={listId}
                autoComplete="off"
                placeholder="从已有会话中选择，或手动输入完整 UMO"
                value={umo}
                disabled={saving}
                onChange={(e) => selectUmo(e.target.value)}
              />
            </label>
            <datalist id={listId}>
              {[...new Set([...options.umos, ...rows.map((row) => row.umo)])].map((id) => <option key={id} value={id} />)}
            </datalist>
            {key && (
              <fieldset className={css.ruleCard} disabled={saving} onChange={() => setNotice("")}>
                <legend className={css.ruleTitle}>{saved ? "编辑覆盖" : "新增覆盖"}</legend>
                <label className={css.field}>
                  <span className={css.label}>双模型编排</span>
                  <select
                    className={css.select}
                    value={value.enabled === null ? "" : String(value.enabled)}
                    onChange={(e) => setDraft({ ...value, enabled: e.target.value === "" ? null : e.target.value === "true" })}
                  >
                    <option value="">继承全局（{global.orchestrator_enabled ? "开启" : "关闭"}）</option>
                    <option value="true">开启</option>
                    <option value="false">关闭</option>
                  </select>
                </label>
                {PROVIDER_FIELDS.map(([field, title]) => (
                  <label key={field} className={css.field}>
                    <span className={css.label}>{title}</span>
                    <ProviderSelect
                      id={`override-${field}`}
                      options={providerIds}
                      value={value[field] ?? ""}
                      empty={`继承全局（${global[`orchestrator_${field}`] || "未选择"}）`}
                      onChange={(id) => setDraft({ ...value, [field]: id || null })}
                    />
                  </label>
                ))}
                {Boolean(value.enabled ?? global.orchestrator_enabled) && (!planner || !executor || planner === executor) && (
                  <span className={css.hint}>需选用两个不同的模型提供商，否则仍使用普通模式。</span>
                )}
                <label className={css.field}>
                  <span className={css.label}>执行评审间隔（轮）</span>
                  <Input
                    type="number" min={0} step={1}
                    value={value.review_cadence ?? ""}
                    placeholder={`继承全局（${global.orchestrator_review_cadence}）`}
                    onChange={(e) => setDraft({ ...value, review_cadence: e.target.value === "" ? null : Number(e.target.value) })}
                  />
                  <span className={css.hint}>留空继承全局，填 0 关闭周期评审。</span>
                </label>
                <div className={css.ruleActions}>
                  {saved && <Button onClick={() => void save(true)}>清除覆盖</Button>}
                  <Button type="submit" variant="primary" disabled={inherited || !draft}>
                    {saving ? "保存中…" : "保存会话覆盖"}
                  </Button>
                </div>
              </fieldset>
            )}
          </form>
          {notice && <span className={css.hint} role="status">{notice}</span>}
          <div className={css.ruleList}>
            <span className={css.label}>已覆盖会话（{rows.length}）</span>
            {rows.map((row) => (
              <button
                key={row.umo}
                type="button"
                disabled={saving}
                className={css.overrideRow}
                aria-pressed={row.umo === key}
                onClick={() => {
                  selectUmo(row.umo);
                  editor.current?.scrollIntoView({ block: "start" });
                }}
              >
                <span>{row.umo}</span>
                <span className={css.hint}>
                  {row.enabled === null ? "继承开关" : row.enabled ? "开启" : "关闭"}
                  {" · 规划 "}{row.planner_provider_id ?? "继承"}
                  {" · 执行 "}{row.executor_provider_id ?? "继承"}
                  {" · 评审 "}{row.review_cadence === null ? "继承" : row.review_cadence ? `每 ${row.review_cadence} 轮` : "关闭"}
                </span>
              </button>
            ))}
          </div>
        </>
      )}
    </div>
  );
}

export function SettingsDialog(props: { open: boolean; onClose: () => void }) {
  const settings = useApp((s) => s.settings);
  const theme = useApp((s) => s.theme);
  const [saving, setSaving] = useState(false);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [draft, setDraft] = useState<Record<string, unknown> | null>(null);
  const [activeId, setActiveId] = useState<SectionId>("general");
  const titleId = useId();
  const closeRef = useRef<HTMLButtonElement | null>(null);

  useEffect(() => {
    if (!props.open) return;
    setDraft(null);
    setError("");
    setActiveId("general");
    setLoading(true);
    app
      .refreshSettings()
      .catch((exc: any) => setError(exc?.message ?? String(exc)))
      .finally(() => setLoading(false));
    // 打开时焦点给关闭按钮（DSH SettingsPanel）；挂载后再取
    const restoreTo = document.activeElement as HTMLElement | null;
    const timer = window.setTimeout(() => closeRef.current?.focus(), 0);
    return () => {
      window.clearTimeout(timer);
      restoreTo?.focus?.();
    };
  }, [props.open]);

  useEffect(() => {
    if (!props.open) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") props.onClose();
    };
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [props.open, props.onClose]);

  if (!props.open) return null;
  const value = draft ?? { ...(settings?.value ?? {}) };
  const properties = settings?.schema.properties ?? {};

  async function onSave() {
    const cadence = value.orchestrator_review_cadence;
    if (cadence !== undefined && (!Number.isSafeInteger(cadence) || Number(cadence) < 0)) {
      setError("执行评审间隔必须是非负整数，填 0 关闭周期评审。");
      return;
    }
    setSaving(true);
    setError("");
    try {
      await app.saveSettings(value as Record<string, unknown>);
      props.onClose();
    } catch (exc: any) {
      setError(exc?.message ?? String(exc));
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className={css.overlay} role="presentation">
      <div className={css.mask} aria-hidden onClick={props.onClose} />
      <div className={css.panel} role="dialog" aria-modal="true" aria-labelledby={titleId}>
        <nav className={css.nav}>
          <div className={css.navTitle} id={titleId}>
            设置
          </div>
          <div className={css.navList}>
            {SECTIONS.filter((row) => row.id !== "overrides" || "orchestrator_enabled" in value).map((row) => (
              <button
                key={row.id}
                type="button"
                className={`${css.navCell}${row.id === activeId ? ` ${css.active}` : ""}`}
                aria-current={row.id === activeId ? "true" : undefined}
                onClick={() => setActiveId(row.id)}
              >
                {navIcon(row.id)}
                <span className={css.navLabel}>{row.label}</span>
              </button>
            ))}
          </div>
        </nav>
        <div className={css.content}>
          <div className={css.header}>
            <div className={css.headerSpacer} />
            <button ref={closeRef} type="button" className={css.close} onClick={props.onClose}>
              <IconCloseOutline16 size={14} />
              <span className={css.hiddenLabel}>关闭</span>
            </button>
          </div>
          <div className={css.options}>
            {activeId === "general" ? (
              <div className={css.form}>
                <div className={css.field}>
                  <span className={css.label}>主题</span>
                  <div className={css.themeRow}>
                    <Button
                      variant={theme === "light" ? "primary" : "outline"}
                      onClick={() => app.setTheme("light")}
                    >
                      浅色
                    </Button>
                    <Button
                      variant={theme === "dark" ? "primary" : "outline"}
                      onClick={() => app.setTheme("dark")}
                    >
                      深色
                    </Button>
                  </div>
                </div>
                {settings === null ? (
                  <p className="muted" style={{ fontSize: 12.5 }}>
                    {loading ? "正在获取插件配置…" : "插件配置不可用（settings.describe 失败）。"}
                  </p>
                ) : null}
                {settings !== null &&
                  Object.entries(value).map(([key, current]) => {
                    const meta: SettingsFieldSchema = properties[key] ?? {};
                    if (meta.condition) {
                      const condMet = Object.entries(meta.condition).every(
                        ([condKey, expected]) => value[condKey] === expected
                      );
                      if (!condMet) return null;
                    }
                    const label = meta.description ?? key;
                    const hintId = `setting-hint-${key}`;
                    const inputId = `setting-input-${key}`;
                    const stringOptions = Array.isArray(meta.options)
                      ? meta.options.filter((option): option is string => typeof option === "string")
                      : [];
                    const isListField = Array.isArray(current) || meta.type === "list";
                    const selectedList = Array.isArray(current)
                      ? current.map((item) => String(item))
                      : [];
                    const hint = meta.hint ? <span id={hintId} className={css.hint}>{meta.hint}</span> : null;
                    if (key === "dispatch_rules") {
                      const rules = current as DispatchRuleDraft[];
                      return (
                        <div key={key} className={css.field}>
                          <span id={inputId} className={css.label}>{label}</span>
                          <div className={css.ruleList} aria-labelledby={inputId} aria-describedby={meta.hint ? hintId : undefined}>
                            {rules.length === 0 ? <span className={css.hint}>暂无规则</span> : null}
                            {rules.map((rule, index) => (
                              <fieldset key={rule.id} className={css.ruleCard}>
                                <legend className={css.ruleTitle}>{rule.name.trim() || "新规则"}</legend>
                                <label className={css.checkRow}>
                                  <span>启用规则</span>
                                  <input
                                    type="checkbox"
                                    className={css.checkbox}
                                    checked={rule.enabled}
                                    onChange={(e) => setDraft({ ...value, [key]: rules.map((item, position) => position === index ? { ...item, enabled: e.target.checked } : item) })}
                                  />
                                </label>
                                <label className={css.field}>
                                  <span className={css.label}>名称</span>
                                  <Input
                                    aria-label="规则名称"
                                    value={rule.name}
                                    onChange={(e) => setDraft({ ...value, [key]: rules.map((item, position) => position === index ? { ...item, name: e.target.value } : item) })}
                                  />
                                </label>
                                <label className={css.field}>
                                  <span className={css.label}>规则说明</span>
                                  <textarea
                                    aria-label="规则说明"
                                    className={css.textarea}
                                    rows={3}
                                    value={rule.instruction}
                                    onChange={(e) => setDraft({ ...value, [key]: rules.map((item, position) => position === index ? { ...item, instruction: e.target.value } : item) })}
                                  />
                                </label>
                                <div className={css.ruleActions}>
                                  <Button variant="ghost" onClick={() => setDraft({ ...value, [key]: [...rules.slice(0, index + 1), createDispatchRule(rule), ...rules.slice(index + 1)] })}>复制规则</Button>
                                  <Button variant="ghost" onClick={() => setDraft({ ...value, [key]: rules.filter((_, position) => position !== index) })}>删除规则</Button>
                                </div>
                              </fieldset>
                            ))}
                            <Button variant="outline" onClick={() => setDraft({ ...value, [key]: [...rules, createDispatchRule()] })}>新增规则</Button>
                          </div>
                          {hint}
                        </div>
                      );
                    }
                    if (typeof current === "boolean" || meta.type === "bool") {
                      return (
                        <div key={key} className={css.field}>
                          <label className={css.checkRow} htmlFor={inputId}>
                            <span>{label}</span>
                            <input
                              id={inputId}
                              type="checkbox"
                              className={css.checkbox}
                              checked={Boolean(current)}
                              aria-describedby={meta.hint ? hintId : undefined}
                              onChange={(e) => setDraft({ ...value, [key]: e.target.checked })}
                            />
                          </label>
                          {hint}
                        </div>
                      );
                    }
                    return (
                      <div key={key} className={css.field}>
                        <label className={css.label} htmlFor={inputId}>{label}</label>
                        {PROVIDER_FIELDS.some(([field]) => key === `orchestrator_${field}`) ? (
                          <ProviderSelect
                            id={inputId}
                            hintId={meta.hint ? hintId : undefined}
                            options={stringOptions}
                            value={String(current ?? "")}
                            empty={stringOptions.length ? "未选择" : "暂无可用的对话提供商"}
                            onChange={(id) => setDraft({ ...value, [key]: id })}
                          />
                        ) : isListField && stringOptions.length > 0 ? (
                          <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
                            <select
                              id={inputId}
                              className={css.select}
                              value=""
                              aria-describedby={meta.hint ? hintId : undefined}
                              onChange={(e) => {
                                const picked = e.target.value;
                                if (picked && !selectedList.includes(picked)) {
                                  setDraft({ ...value, [key]: [...selectedList, picked] });
                                }
                              }}
                            >
                              <option value="">+ 从当前已有工具中选择添加…</option>
                              {stringOptions
                                .filter((opt) => !selectedList.includes(opt))
                                .map((option) => (
                                  <option key={option} value={option}>
                                    {option}
                                  </option>
                                ))}
                            </select>
                            {selectedList.length > 0 ? (
                              <div style={{ display: "flex", flexWrap: "wrap", gap: 6 }}>
                                {selectedList.map((item) => (
                                  <Button
                                    key={item}
                                    variant="outline"
                                    onClick={() =>
                                      setDraft({
                                        ...value,
                                        [key]: selectedList.filter((x) => x !== item),
                                      })
                                    }
                                  >
                                    {item} ×
                                  </Button>
                                ))}
                              </div>
                            ) : null}
                            <ListInput
                              values={selectedList}
                              onChange={(items) => setDraft({ ...value, [key]: items })}
                            />
                          </div>
                        ) : stringOptions.length > 0 ? (
                          <select
                            id={inputId}
                            className={css.select}
                            value={String(current ?? "")}
                            aria-describedby={meta.hint ? hintId : undefined}
                            onChange={(e) => setDraft({ ...value, [key]: e.target.value })}
                          >
                            {!stringOptions.includes(String(current ?? "")) && current !== undefined ? (
                              <option value={String(current)} disabled>{String(current)}</option>
                            ) : null}
                            {stringOptions.map((option) => <option key={option} value={option}>{option}</option>)}
                          </select>
                        ) : isListField ? (
                          <ListInput
                            id={inputId}
                            hintId={meta.hint ? hintId : undefined}
                            values={selectedList}
                            onChange={(items) => setDraft({ ...value, [key]: items })}
                          />
                        ) : typeof current === "number" || meta.type === "int" || meta.type === "float" ? (
                          <Input
                            id={inputId}
                            type="number"
                            step={meta.type === "float" ? "any" : 1}
                            min={key === "orchestrator_review_cadence" ? 0 : key === "max_workers" ? 1 : key === "session_idle_timeout_hours" ? 0.1 : undefined}
                            max={key === "max_workers" ? 16 : undefined}
                            value={String(current)}
                            aria-describedby={meta.hint ? hintId : undefined}
                            onChange={(e) => setDraft({ ...value, [key]: Number(e.target.value) })}
                          />
                        ) : key === "dispatch_prompt_template" ? (
                          <textarea
                            id={inputId}
                            className={css.textarea}
                            value={String(current ?? "")}
                            rows={4}
                            aria-describedby={meta.hint ? hintId : undefined}
                            onChange={(e) => setDraft({ ...value, [key]: e.target.value })}
                          />
                        ) : (
                          <Input
                            id={inputId}
                            value={String(current ?? "")}
                            aria-describedby={meta.hint ? hintId : undefined}
                            onChange={(e) => setDraft({ ...value, [key]: e.target.value })}
                          />
                        )}
                        {hint}
                      </div>
                    );
                  })}
                {error ? <p className="error-text">{error}</p> : null}
              </div>
            ) : activeId === "overrides" && settings ? (
              <OrchestratorOverrides settings={settings} />
            ) : (
              <div className={css.form}>
                <div className={css.aboutRow}>
                  <IconThinkOutline16 size={16} />
                  <span>代理女仆 · AstrBot 插件</span>
                </div>
                <p className="muted" style={{ margin: 0, fontSize: 12.5 }}>
                  前端界面基于 Kimi 设计语言。
                </p>
              </div>
            )}
          </div>
          {activeId === "general" ? (
            <div className={css.footer}>
              <Button variant="ghost" onClick={props.onClose}>
                取消
              </Button>
              <Button variant="primary" onClick={() => void onSave()} disabled={saving}>
                {saving ? "保存中…" : "保存"}
              </Button>
            </div>
          ) : null}
        </div>
      </div>
    </div>
  );
}
