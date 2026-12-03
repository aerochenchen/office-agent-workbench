export interface TreeEntry {
  name: string;
  path: string;
  is_dir: boolean;
}

export type SkillTier = "light" | "heavy";
export type SkillSource = "bundled" | "user";

export interface SkillMeta {
  id: string;
  name: string;
  display_name?: string;
  description: string;
  /** 文书通生成的一句中文简介，不写进技能包。 */
  summary?: string;
  version: string;
  tier: SkillTier;
  min_ram_gb: number | null;
  permissions?: string[];
  enabled: boolean;
  source?: SkillSource;
  overridden?: boolean;
  can_uninstall?: boolean;
  can_export?: boolean;
}

export interface SkillInspect {
  id: string;
  name: string;
  display_name?: string;
  description: string;
  summary?: string;
  version: string;
  tier: SkillTier;
  min_ram_gb: number | null;
  permissions: string[];
  shared_scripts?: string[];
  enabled?: boolean;
  source?: SkillSource;
  overridden?: boolean;
  can_uninstall?: boolean;
  can_export?: boolean;
}

export interface SkillReplaceInfo {
  existing_id: string;
  existing_version: string | null;
  incoming_version: string;
  is_bundled: boolean;
  installed: boolean;
  requires_force: boolean;
  will_override_bundled: boolean;
}

export interface SkillValidation {
  ok: boolean;
  errors: string[];
  warnings: string[];
}

export interface SkillInspectResult {
  skill: SkillInspect;
  validation: SkillValidation;
  /** Portable packages no longer need inferred version/tier/display_name fills. */
  auto_fixes?: string[];
  /** True when applying auto_fixes would make the package installable. */
  can_install_with_fixes?: boolean;
  replace?: SkillReplaceInfo | null;
}

export interface SkillInstallResult {
  ok: boolean;
  skill: SkillInspect;
  validation: SkillValidation;
}

/** Runtime 400 detail when skill install/inspect fails validation. */
export interface SkillErrorDetail {
  error?: string;
  errors?: string[];
  warnings?: string[];
  validation?: SkillValidation;
}

export interface ToolEvent {
  name: string;
  args: Record<string, unknown>;
  result: unknown;
}

export interface MemoryHabit {
  topic: string;
  text: string;
  updated_at?: number;
}

export interface MemoryRecent {
  text: string;
  updated_at?: number;
}

export interface MemoryCrystallized {
  signature: string;
  skill_id: string;
  display_name: string;
  version?: string;
  updated_at?: number;
}

export interface MemorySnapshot {
  habits: MemoryHabit[];
  recent: MemoryRecent[];
  can_undo: boolean;
  crystallized?: MemoryCrystallized[];
}

export interface MemoryUpdateEvent {
  topics: string[];
  recent_line?: string;
  can_undo?: boolean;
  changed?: boolean;
  skill_id?: string;
  display_name?: string;
}

export interface ChatReply {
  reply: string;
  tool_events: ToolEvent[];
  session_id: string;
  memory_update?: MemoryUpdateEvent;
}

export type MessageRole = "user" | "assistant" | "error";

export type LiveStepStatus = "running" | "ok" | "fail";

export interface LiveStep {
  id: string;
  name: string;
  label: string;
  status: LiveStepStatus;
  summary?: string;
}

export type AssistantPhase = "pending" | "live" | "done";

export interface ChatMessage {
  id: string;
  role: MessageRole;
  content: string;
  /** Workspace paths attached to this user turn. Shown as filenames in the transcript. */
  attachments?: string[];
  toolEvents?: ToolEvent[];
  /** In-progress assistant bubble (A0 placeholder / B1 live stream). */
  phase?: AssistantPhase;
  liveSteps?: LiveStep[];
  startedAt?: number;
  /** Server-assigned UUID for one chat turn (SSE started). */
  turnId?: string;
  statusPhase?: "planning" | "tools" | "finishing";
  stepsExpanded?: boolean;
  /** Post-turn memory note shown under the assistant reply. */
  memoryNote?: MemoryUpdateEvent;
}

export interface SessionMeta {
  id: string;
  workspace_path: string;
  title: string;
  created_at: number;
  updated_at: number;
}

export interface SessionUiLiveStep {
  id: string;
  name: string;
  label: string;
  status: LiveStepStatus;
  summary?: string;
}

export interface SessionUiMessage {
  role: "user" | "assistant";
  content: string;
  live_steps?: SessionUiLiveStep[];
  /** Relative paths recovered from a stored user turn. */
  attachments?: string[];
}

export type PermissionMode = "cautious" | "standard" | "trust_workspace";
export type DeploymentProfile = "standard" | "local";

export interface RuntimeConfig {
  api_base: string;
  /** Local form draft only; empty after GET /config. */
  api_key: string;
  api_key_masked?: string;
  api_key_set?: boolean;
  model: string;
  allowed_hosts: string[];
  permission_mode: PermissionMode;
  deployment_profile?: DeploymentProfile;
  allow_workspace_scripts?: boolean;
  require_script_sandbox?: boolean;
  /** 使用本机问答通。缺省为开。 */
  use_wenda_tong?: boolean;
}

export type WendaState = "absent" | "stopped" | "ready";

export interface WendaCompanion {
  enabled: boolean;
  state: WendaState;
}

export interface PermissionRequestEvent {
  id: string;
  tool: string;
  summary: string;
  session_id: string;
  destination?: string;
  path?: string;
}

export interface ChatStreamHandlers {
  onStarted?: (sessionId: string, turnId?: string) => void;
  onStatus?: (phase: string) => void;
  onToolStart?: (ev: {
    id: string;
    name: string;
    label: string;
    args_summary?: string;
    turn_id?: string;
  }) => void;
  onToolDone?: (ev: {
    id: string;
    name: string;
    label: string;
    ok: boolean;
    summary?: string;
    turn_id?: string;
  }) => void;
  onPermissionRequest?: (ev: PermissionRequestEvent) => void;
  onFinal?: (reply: ChatReply) => void;
  onMemoryUpdated?: (ev: MemoryUpdateEvent) => void;
  onError?: (message: string) => void;
}
