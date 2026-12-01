import { useEffect, useMemo, useState, type MouseEvent } from "react";
import {
  APP_NAME,
  APP_TAGLINE,
  APP_VERSION,
  OSS_CREDITS,
  STUDIO_NAME,
  STUDIO_WEBSITE_LABEL,
  STUDIO_WEBSITE_URL,
  SUPPORT_EMAIL,
} from "../lib/brand";
import { GUIDE_MORE_HELP, GUIDE_PILLARS } from "../lib/guide";
import type {
  MemoryHabit,
  MemorySnapshot,
  PermissionMode,
  RuntimeConfig,
  WendaState,
} from "../lib/types";
import { runtimeClient } from "../lib/runtimeClient";
import { WENDA_SWITCH_OFF, wendaLamp, wendaStatusText } from "../lib/wendaStatus";
import { openHttpsUrl, readOssNoticeText } from "../lib/tauri";
import {
  applyUiFontScale,
  applyUiTheme,
  readUiFontScale,
  readUiTheme,
  UI_FONT_SCALE_OPTIONS,
  UI_THEME_OPTIONS,
  writeUiFontScale,
  writeUiTheme,
  type UiFontScale,
  type UiTheme,
} from "../lib/uiPreferences";
import AiContentReportModal from "./AiContentReportModal";
import MemoryManager from "./MemoryManager";
import "./SettingsModal.css";

export type SettingsTab =
  | "appearance"
  | "model"
  | "memory"
  | "permission"
  | "connection"
  | "guide"
  | "about";

interface Props {
  open: boolean;
  initial: RuntimeConfig;
  initialTab?: SettingsTab;
  onClose: () => void;
  onSave: (partial: Partial<RuntimeConfig>) => Promise<void>;
  memory?: {
    load: () => Promise<MemorySnapshot>;
    save: (body: {
      habits: MemoryHabit[];
      recent: Array<{ text: string; updated_at?: number }>;
    }) => Promise<MemorySnapshot>;
    onOpenSkills?: () => void;
  };
}

const SETTINGS_TABS: ReadonlyArray<{ id: SettingsTab; label: string }> = [
  { id: "model", label: "模型" },
  { id: "appearance", label: "外观" },
  { id: "memory", label: "记忆" },
  { id: "permission", label: "安全" },
  { id: "connection", label: "连接" },
  { id: "guide", label: "说明" },
  { id: "about", label: "关于" },
];

const PERMISSION_MODE_OPTIONS: { value: PermissionMode; label: string; hint: string }[] = [
  { value: "cautious", label: "谨慎", hint: "每次写入、跑脚本、读取未附加文件都需确认" },
  { value: "standard", label: "标准（默认）", hint: "首次确认后，同会话同操作可记住" },
  { value: "trust_workspace", label: "信任此文件夹", hint: "本会话内自动允许写入与跑技能脚本；工作区自定义脚本仍需单独开启" },
];

/** Common OpenAI-compatible model ids; unknown values fall back to「自定义」. */
const MODEL_PRESETS: ReadonlyArray<{ id: string; label: string }> = [
  { id: "deepseek-v4-flash", label: "DeepSeek V4 Flash" },
  { id: "deepseek-v4-pro", label: "DeepSeek V4 Pro" },
];

const MODEL_CUSTOM = "__custom__";

const MODEL_PAGE_NOTES = [
  "不自带云模型。填入接口地址和密钥即可对话，材料留在本机。",
  "以 DeepSeek 为例：Flash 更快，Pro 更强；地址 https://api.deepseek.com。密钥在开放平台创建，只存本机。其它服务选「自定义」。",
] as const;

function resolveModelPreset(modelName: string, localDeploy: boolean): string {
  if (localDeploy) return MODEL_CUSTOM;
  const trimmed = modelName.trim();
  if (MODEL_PRESETS.some((p) => p.id === trimmed)) return trimmed;
  return MODEL_CUSTOM;
}

export default function SettingsModal({
  open,
  initial,
  initialTab,
  onClose,
  onSave,
  memory,
}: Props) {
  const [tab, setTab] = useState<SettingsTab>("model");
  const [apiBase, setApiBase] = useState(initial.api_base);
  const [apiKey, setApiKey] = useState(initial.api_key);
  const [model, setModel] = useState(initial.model);
  const isLocalDeploy = initial.deployment_profile === "local";
  const [modelPreset, setModelPreset] = useState(() =>
    resolveModelPreset(initial.model, initial.deployment_profile === "local"),
  );
  const [permissionMode, setPermissionMode] = useState<PermissionMode>(
    initial.permission_mode ?? "standard",
  );
  const [allowWorkspaceScripts, setAllowWorkspaceScripts] = useState(
    Boolean(initial.allow_workspace_scripts),
  );
  const [useWendaTong, setUseWendaTong] = useState(initial.use_wenda_tong !== false);
  const [wendaState, setWendaState] = useState<WendaState>("absent");
  const [fontScale, setFontScale] = useState<UiFontScale>(() => readUiFontScale());
  const [uiTheme, setUiTheme] = useState<UiTheme>(() => readUiTheme());
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [noticeBusy, setNoticeBusy] = useState(false);
  const [noticeError, setNoticeError] = useState<string | null>(null);
  const [noticeText, setNoticeText] = useState<string | null>(null);
  const [studioLinkError, setStudioLinkError] = useState<string | null>(null);
  const [reportOpen, setReportOpen] = useState(false);

  useEffect(() => {
    return () => {
      applyUiFontScale(readUiFontScale());
      applyUiTheme(readUiTheme());
    };
  }, []);

  useEffect(() => {
    if (open) {
      setTab(initialTab ?? "model");
      setApiBase(initial.api_base);
      setApiKey(initial.api_key);
      setModel(initial.model);
      setModelPreset(resolveModelPreset(initial.model, initial.deployment_profile === "local"));
      setPermissionMode(initial.permission_mode ?? "standard");
      setAllowWorkspaceScripts(Boolean(initial.allow_workspace_scripts));
      setUseWendaTong(initial.use_wenda_tong !== false);
      setFontScale(readUiFontScale());
      setUiTheme(readUiTheme());
      setError(null);
      setNoticeError(null);
      setNoticeText(null);
      setStudioLinkError(null);
    }
  }, [open, initial, initialTab]);

  useEffect(() => {
    if (!open) return;
    let cancelled = false;
    runtimeClient
      .getWendaCompanion()
      .then((status) => {
        if (!cancelled && (status.state === "ready" || status.state === "stopped" || status.state === "absent")) {
          setWendaState(status.state);
        }
      })
      .catch(() => {
        if (!cancelled) setWendaState("absent");
      });
    return () => {
      cancelled = true;
    };
  }, [open]);

  const editable =
    tab === "appearance" || tab === "model" || tab === "permission" || tab === "connection";
  const viewingNotice = noticeText !== null;

  const permissionModeOptions = PERMISSION_MODE_OPTIONS;

  const permissionHint = useMemo(
    () => permissionModeOptions.find((o) => o.value === permissionMode)?.hint,
    [permissionMode, permissionModeOptions],
  );

  const pageNotes = useMemo(() => {
    if (tab === "appearance") {
      const themeHint = UI_THEME_OPTIONS.find((o) => o.value === uiTheme)?.hint;
      const fontHint = UI_FONT_SCALE_OPTIONS.find((o) => o.value === fontScale)?.hint;
      return [
        themeHint ? `${themeHint}。切换后即时预览，点保存后记住偏好。` : "",
        fontHint ? `${fontHint}。切换后即时预览，点保存后记住偏好。` : "",
      ].filter(Boolean);
    }
    if (tab === "model") {
      if (!isLocalDeploy) return [...MODEL_PAGE_NOTES];
      return [
        "本地部署版本只连接本机或单位内网的模型服务。请填写内网地址（IP 或内网域名，如 http://127.0.0.1:8000/v1），公网 DeepSeek/OpenAI 等会被拒绝。",
        "填写内网或本机 OpenAI 兼容服务给出的模型名。",
        "填写本机或单位内网地址（如 http://127.0.0.1:8000/v1 或专网 IP）。公网 DeepSeek/OpenAI 等会被拒绝。",
        "内网服务若不校验密钥可留空；填写后仅保存在本机。",
      ];
    }
    if (tab === "memory" && memory) {
      return ["记下你的偏好，之后都会按这个办。点添加，或说「记住……」。"];
    }
    if (tab === "permission") {
      return [
        permissionHint ?? "",
        initial.deployment_profile === "local"
          ? "本地部署版：模型地址限本机或内网；自定义脚本默认关闭，可手动开启。"
          : "",
        allowWorkspaceScripts
          ? "已开启：助手可在工作区写并运行临时脚本，能力更强，也可能改动工作区文件。技能脚本不受影响。"
          : "默认关闭：助手不能自写自跑工作区脚本，复杂自动化会弱一些。技能功能不受影响。",
      ].filter(Boolean);
    }
    if (tab === "connection") {
      return [
        "打开问答通后，文书通可以检索已入库资料。结果带页码或节，数据留在本机。",
        useWendaTong
          ? "灯亮表示已经可以检索。未安装或未打开时，文书通照常办文。"
          : "已关闭。文书通不会检索问答通，办文不受影响。",
      ];
    }
    return [];
  }, [
    allowWorkspaceScripts,
    fontScale,
    initial.deployment_profile,
    isLocalDeploy,
    memory,
    permissionHint,
    tab,
    uiTheme,
    useWendaTong,
  ]);

  const lamp = wendaLamp(wendaState, useWendaTong);

  if (!open) return null;

  function handleClose() {
    applyUiFontScale(readUiFontScale());
    applyUiTheme(readUiTheme());
    onClose();
  }

  function handleFontScaleChange(next: UiFontScale) {
    setFontScale(next);
    applyUiFontScale(next);
  }

  function handleThemeChange(next: UiTheme) {
    setUiTheme(next);
    applyUiTheme(next);
  }

  async function handleOpenNotice() {
    setNoticeBusy(true);
    setNoticeError(null);
    try {
      const text = await readOssNoticeText();
      setNoticeText(text);
    } catch (err) {
      setNoticeError(err instanceof Error ? err.message : "无法打开开源许可文件");
    } finally {
      setNoticeBusy(false);
    }
  }

  function handleCloseNotice() {
    setNoticeText(null);
    setNoticeError(null);
  }

  async function handleOpenStudioSite(event: MouseEvent<HTMLAnchorElement>) {
    event.preventDefault();
    setStudioLinkError(null);
    try {
      await openHttpsUrl(STUDIO_WEBSITE_URL);
    } catch (err) {
      setStudioLinkError(err instanceof Error ? err.message : "无法打开网站");
    }
  }

  function handleModelPresetChange(value: string) {
    setModelPreset(value);
    if (value !== MODEL_CUSTOM) {
      setModel(value);
    }
  }

  async function handleSave() {
    if (allowWorkspaceScripts && !initial.allow_workspace_scripts) {
      const ok = window.confirm(
        "开启后，助手可在工作区编写并运行临时 Python 程序，可能改动其中的文件。\n\n确定开启吗？",
      );
      if (!ok) {
        return;
      }
    }
    setSaving(true);
    setError(null);
    try {
      writeUiFontScale(fontScale);
      applyUiFontScale(fontScale);
      writeUiTheme(uiTheme);
      applyUiTheme(uiTheme);
      const partial: Partial<RuntimeConfig> = {
        api_base: apiBase.trim(),
        model: model.trim(),
        permission_mode: permissionMode,
        allow_workspace_scripts: allowWorkspaceScripts,
        use_wenda_tong: useWendaTong,
      };
      const trimmedKey = apiKey.trim();
      if (trimmedKey) {
        partial.api_key = trimmedKey;
      } else if (!initial.api_key_set) {
        partial.api_key = "";
      }
      await onSave(partial);
    } catch (err) {
      setError(err instanceof Error ? err.message : "保存失败");
    } finally {
      setSaving(false);
    }
  }

  return (
    <section className="flat-page flat-page--settings" aria-label="设置">
      <div className="flat-page-column">
        <header className="flat-page-toolbar">
          <h1 className="flat-page-title">{viewingNotice ? "开源许可" : "设置"}</h1>
        </header>

        <div className="settings-layout">
          {!viewingNotice ? (
            <>
          <div className="flat-tabs" role="tablist" aria-label="设置分类">
            {SETTINGS_TABS.map((item) => (
              <button
                key={item.id}
                type="button"
                role="tab"
                className={tab === item.id ? "is-on" : ""}
                aria-selected={tab === item.id}
                onClick={() => setTab(item.id)}
              >
                {item.label}
              </button>
            ))}
          </div>

          <div className="settings-pane">
            {tab === "appearance" && (
              <section className="settings-section" aria-labelledby="settings-appearance-title">
                <h3 id="settings-appearance-title" className="settings-section-title">
                  外观
                </h3>
                <label className="field">
                  <span className="field-label">界面主题</span>
                  <select
                    className="field-input"
                    value={uiTheme}
                    onChange={(e) => handleThemeChange(e.currentTarget.value as UiTheme)}
                  >
                    {UI_THEME_OPTIONS.map((opt) => (
                      <option key={opt.value} value={opt.value}>
                        {opt.label}
                      </option>
                    ))}
                  </select>
                </label>
                <label className="field">
                  <span className="field-label">界面文字大小</span>
                  <select
                    className="field-input"
                    value={fontScale}
                    onChange={(e) => handleFontScaleChange(e.currentTarget.value as UiFontScale)}
                  >
                    {UI_FONT_SCALE_OPTIONS.map((opt) => (
                      <option key={opt.value} value={opt.value}>
                        {opt.label}
                      </option>
                    ))}
                  </select>
                </label>
              </section>
            )}

            {tab === "memory" && memory && (
              <MemoryManager
                active={open && tab === "memory"}
                load={memory.load}
                save={memory.save}
                onOpenSkills={memory.onOpenSkills}
              />
            )}

            {tab === "memory" && !memory && (
              <section className="settings-section">
                <p className="settings-permission-hint">记忆功能暂不可用。</p>
              </section>
            )}

            {tab === "model" && (
              <section className="settings-section" aria-labelledby="settings-model-title">
                <h3 id="settings-model-title" className="settings-section-title">
                  模型
                </h3>

                {!isLocalDeploy && (
                  <div className="settings-field-block">
                    <label className="field">
                      <span className="field-label">选用模型</span>
                      <select
                        className="field-input"
                        value={modelPreset}
                        onChange={(e) => handleModelPresetChange(e.currentTarget.value)}
                      >
                        {MODEL_PRESETS.map((p) => (
                          <option key={p.id} value={p.id}>
                            {p.label}
                          </option>
                        ))}
                        <option value={MODEL_CUSTOM}>自定义…</option>
                      </select>
                    </label>
                  </div>
                )}

                {(isLocalDeploy || modelPreset === MODEL_CUSTOM) && (
                  <div className="settings-field-block">
                    <label className="field">
                      <span className="field-label">模型名称</span>
                      <input
                        className="field-input"
                        value={model}
                        onChange={(e) => setModel(e.currentTarget.value)}
                        placeholder={isLocalDeploy ? "内网服务提供的模型名" : "例如 deepseek-v4-flash"}
                      />
                    </label>
                  </div>
                )}

                <div className="settings-subsection">
                  <h4 className="settings-subsection-title">连接设置</h4>

                  <div className="settings-field-block">
                    <label className="field">
                      <span className="field-label">API Base（接口地址）</span>
                      <input
                        className="field-input"
                        value={apiBase}
                        onChange={(e) => setApiBase(e.currentTarget.value)}
                        placeholder={
                          initial.deployment_profile === "local"
                            ? "http://127.0.0.1:8000/v1"
                            : "https://api.deepseek.com"
                        }
                      />
                    </label>
                  </div>

                  <div className="settings-field-block">
                    <label className="field">
                      <span className="field-label">API Key（密钥）</span>
                      <input
                        className="field-input"
                        type="password"
                        value={apiKey}
                        onChange={(e) => setApiKey(e.currentTarget.value)}
                        placeholder={
                          initial.api_key_set
                            ? `已保存 ${initial.api_key_masked || "***"}；留空不修改`
                            : isLocalDeploy
                              ? "可留空"
                              : "粘贴 API Key"
                        }
                      />
                    </label>
                  </div>
                </div>

                {error && <p className="field-error">{error}</p>}
              </section>
            )}

            {tab === "permission" && (
              <section className="settings-section" aria-labelledby="settings-permission-title">
                <h3 id="settings-permission-title" className="settings-section-title">
                  安全
                </h3>
                <label className="field">
                  <span className="field-label">工具确认策略</span>
                  <select
                    className="field-input"
                    value={permissionMode}
                    onChange={(e) => setPermissionMode(e.currentTarget.value as PermissionMode)}
                  >
                    {permissionModeOptions.map((opt) => (
                      <option key={opt.value} value={opt.value}>
                        {opt.label}
                      </option>
                    ))}
                  </select>
                </label>
                <label className="field field--checkbox">
                  <span className="field-label">允许运行工作区内的自定义脚本</span>
                  <input
                    type="checkbox"
                    checked={allowWorkspaceScripts}
                    onChange={(e) => setAllowWorkspaceScripts(e.currentTarget.checked)}
                  />
                </label>
              </section>
            )}

            {tab === "connection" && (
              <section className="settings-section" aria-labelledby="settings-connection-title">
                <h3 id="settings-connection-title" className="settings-section-title">
                  连接
                </h3>
                <div className="connection-status" role="status">
                  <span
                    className={`connection-lamp connection-lamp--${lamp.tone}`}
                    aria-hidden="true"
                  />
                  <span className="connection-status-label">{lamp.label}</span>
                </div>
                <label className="field field--checkbox">
                  <span className="field-label">连接问答通</span>
                  <input
                    type="checkbox"
                    checked={useWendaTong}
                    onChange={(e) => setUseWendaTong(e.currentTarget.checked)}
                  />
                </label>
                <p className="settings-permission-hint">
                  {useWendaTong ? wendaStatusText(wendaState) : WENDA_SWITCH_OFF}
                </p>
              </section>
            )}

            {tab === "guide" && (
              <section className="settings-guide" aria-labelledby="settings-guide-title">
                <h3 id="settings-guide-title" className="settings-section-title">
                  说明
                </h3>
                <ul className="settings-guide-list">
                  {GUIDE_PILLARS.map((p) => (
                    <li key={p.id} className="settings-guide-item">
                      <div className="settings-guide-item-title">{p.title}</div>
                      <p className="settings-guide-item-body">{p.body}</p>
                    </li>
                  ))}
                </ul>
                <div className="settings-guide-more">
                  <p className="settings-guide-item-body">{GUIDE_MORE_HELP}</p>
                </div>
              </section>
            )}

            {tab === "about" && (
              <section className="settings-about" aria-labelledby="settings-about-title">
                <h3 id="settings-about-title" className="settings-section-title">
                  关于
                </h3>
                <div className="settings-about-product">
                  <div className="settings-about-name">{APP_NAME}</div>
                  <div className="settings-about-tagline">{APP_TAGLINE}</div>
                  <div className="settings-about-version">版本 {APP_VERSION}</div>
                  <div className="settings-about-studio">
                    {STUDIO_NAME}
                    <span className="settings-about-studio-sep" aria-hidden="true">
                      {" · "}
                    </span>
                    <a
                      className="settings-about-studio-link"
                      href={STUDIO_WEBSITE_URL}
                      target="_blank"
                      rel="noopener noreferrer"
                      aria-label={`${STUDIO_NAME}网站`}
                      onClick={(e) => void handleOpenStudioSite(e)}
                    >
                      {STUDIO_WEBSITE_LABEL}
                    </a>
                  </div>
                  {studioLinkError ? <p className="field-error">{studioLinkError}</p> : null}
                </div>

                <div className="settings-about-oss">
                  <div className="settings-about-oss-label">开源致谢</div>
                  <p className="settings-about-oss-lead">
                    本产品基于以下开源组件构建（及更多依赖）：
                  </p>
                  <ul className="settings-about-oss-list">
                    {OSS_CREDITS.map((item) => (
                      <li key={item.name}>
                        <span className="settings-about-oss-name">{item.name}</span>
                        <span className="settings-about-oss-license">{item.license}</span>
                      </li>
                    ))}
                  </ul>
                  <p className="settings-about-oss-note">
                    本软件使用开源组件构建。上表为主要致谢；完整第三方清单与许可协议可点下方查看。
                  </p>
                  <button
                    type="button"
                    className="btn btn--ghost settings-about-notice-btn"
                    disabled={noticeBusy}
                    onClick={() => void handleOpenNotice()}
                  >
                    {noticeBusy ? "加载中…" : "查看开源许可"}
                  </button>
                  {noticeError ? <p className="field-error">{noticeError}</p> : null}
                </div>

                <div className="settings-about-report">
                  <div className="settings-about-oss-label">生成式 AI 内容</div>
                  <p className="settings-about-oss-lead">
                    助手回复由您配置的模型生成。若内容不当或有害，可向开发者举报（
                    {SUPPORT_EMAIL}）。
                  </p>
                  <button
                    type="button"
                    className="btn btn--ghost settings-about-notice-btn"
                    onClick={() => setReportOpen(true)}
                  >
                    举报不当 AI 内容
                  </button>
                </div>
              </section>
            )}
          </div>
            </>
          ) : (
            <div className="settings-notice-pane" role="region" aria-label="开源许可">
              {noticeError ? <p className="field-error">{noticeError}</p> : null}
              <pre className="settings-notice-text" tabIndex={0}>
                {noticeText}
              </pre>
            </div>
          )}
        </div>

        {!viewingNotice && pageNotes.length > 0 ? (
          <div className="flat-page-note">
            {pageNotes.map((note) => (
              <p key={note}>{note}</p>
            ))}
          </div>
        ) : null}

        <div className="flat-page-actions">
          {viewingNotice ? (
            <button type="button" className="btn btn--ghost" onClick={handleCloseNotice}>
              返回关于
            </button>
          ) : (
            <>
              <button type="button" className="btn btn--ghost" onClick={handleClose}>
                {editable ? "取消" : "关闭"}
              </button>
              {editable ? (
                <button type="button" className="btn btn--primary" onClick={handleSave} disabled={saving}>
                  {saving ? "保存中…" : "保存"}
                </button>
              ) : null}
            </>
          )}
        </div>
      </div>
      <AiContentReportModal
        open={reportOpen}
        target={null}
        onClose={() => setReportOpen(false)}
      />
    </section>
  );
}
