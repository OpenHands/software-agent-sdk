/**
 * AgentProfile — TypeScript mirror of the Python SDK's
 * `openhands.sdk.profiles.agent_profile` module.
 *
 * The AgentProfile union is discriminated on `agent_kind` and carries
 * *references* (llm_profile_ref / mcp_server_refs) rather than resolved
 * credentials, mirroring the Python design. See epic #3713.
 */

import type { ACPProviderKey } from './acp';
import type { MCPJsonValue } from './api';

// ── Shared supporting types ──────────────────────────────────────────────────

/** Discriminator across the {@link AgentProfile} union. */
export type AgentKind = 'openhands' | 'acp';

/** ACP backend selector: a built-in provider key or the `'custom'` sentinel. */
export type ACPServerKind = ACPProviderKey | 'custom';

/** Secret-free critic/refinement policy stored inside an OpenHands profile. */
export interface ProfileVerificationSettings {
  critic_enabled: boolean;
  critic_mode: string;
  enable_iterative_refinement: boolean;
  critic_threshold: number;
  max_refinement_iterations: number;
  critic_server_url: string | null;
  critic_model_name: string | null;
}

/** Sandbox launch metadata read by the host that provisions sandboxes. */
export interface ProfileSandboxSettings {
  /** Id of a sandbox spec advertised by the host. */
  spec_id: string;
}

/** A tool selected by name, with optional `create()` params. */
export interface ProfileToolSpec {
  name: string;
  params?: Record<string, MCPJsonValue>;
}

// ── Profile variants ─────────────────────────────────────────────────────────

interface AgentProfileBase {
  schema_version?: number;
  /** Stable UUID handle — never changes on rename. */
  id: string;
  /** Human-facing, renameable key. */
  name: string;
  /** Monotonic revision counter, bumped on each saved edit. */
  revision: number;
  /**
   * Which of the user's globally configured MCP servers to expose.
   * `null` = all; `[]` = none; a non-null list = filter to the named keys.
   */
  mcp_server_refs: string[] | null;
  /**
   * Which of the user's saved secrets to expose. Names only — the values live
   * in the secrets store. `null` = all; `[]` = none; a non-null list = filter
   * to the named keys. Strict: nothing is added back, so an ACP profile must
   * list its own provider credential to receive it.
   */
  secret_refs?: string[] | null;
  /**
   * Which of the user's connected built-in integrations to expose. `null` = all;
   * `[]` = none; a non-null list = filter to the named integrations.
   */
  integration_refs?: string[] | null;
  /**
   * Which of the host's sets of secrets a `null` `secret_refs` stands for.
   * The values are the host's own; `null` or absent = the host's default set.
   */
  secret_scope?: string | null;
  /**
   * Which of the host's sets of MCP servers a `null` `mcp_server_refs` stands
   * for. The values are the host's own; `null` or absent = the host's default
   * set.
   */
  mcp_server_scope?: string | null;
  /** `null` or absent leaves image selection to the host's defaults. */
  sandbox?: ProfileSandboxSettings | null;
  /**
   * How the host places a new conversation among the user's running
   * sandboxes. The values are the host's own; `null` or absent = the host's
   * default strategy.
   */
  sandbox_grouping_strategy?: string | null;
  /**
   * How much of the host's API the credentials inside a new sandbox may use.
   * The values are the host's own; `null` or absent = the host's default level.
   */
  sandbox_permission_level?: string | null;
}

/** `agent_kind="openhands"` variant — references an LLM profile by name. */
export interface OpenHandsAgentProfile extends AgentProfileBase {
  agent_kind: 'openhands';
  /** Name of the default LLM route to resolve. */
  llm_profile_ref: string;
  /** LLM routes available to this profile; 'all' exposes every saved route at launch. */
  available_llm_profile_refs?: string[] | 'all' | null;
  agent: string;
  /**
   * Names of server-discovered skills to exclude (a deny-list over the
   * catalog). `[]` = all discovered skills; an unknown name is a no-op.
   */
  disabled_skills?: string[];
  /** Public-catalog skills to load; `null` = all, `[]` = none. User/project skills are unaffected. */
  public_skills?: string[] | null;
  /** Replaces the built-in persona, keeping capability guidance; needs `profile_persona_v1`. */
  persona?: string | null;
  system_message_suffix: string | null;
  condenser: unknown;
  verification: ProfileVerificationSettings;
  /** Enables the built-in task-routing tool, which uses `meta_profile_ref`. */
  enable_classify_and_switch_llm_tool?: boolean;
  /** Meta-profile the routing tool uses; `null` = the first one in the store. */
  meta_profile_ref?: string | null;
  /** Tools to launch with; `null` = the server's standard set. */
  tools: ProfileToolSpec[] | null;
  tool_concurrency_limit: number;
}

/** `agent_kind="acp"` variant — names an ACP backend; stores no credential. */
export interface ACPAgentProfile extends AgentProfileBase {
  agent_kind: 'acp';
  /** ACP provider key, or `'custom'` for a user-supplied command. */
  acp_server: ACPServerKind;
  acp_model: string | null;
  /** Reasoning effort; `null` or omitted lets the ACP server pick its default. */
  acp_effort?: string | null;
  acp_session_mode: string | null;
  acp_prompt_timeout: number;
  /** Timeout (seconds) for ACP server startup. */
  acp_startup_timeout?: number;
  acp_command: string | null;
  acp_args: string[] | null;
}

/**
 * Discriminated union on `agent_kind`. Use the `agent_kind` field to narrow:
 * ```ts
 * if (profile.agent_kind === 'openhands') { ... }
 * ```
 */
export type AgentProfile = OpenHandsAgentProfile | ACPAgentProfile;

/**
 * Request body for `POST /api/agent-profiles/{name}` (create or overwrite).
 *
 * Discriminated on `agent_kind`, so a payload cannot mix fields from the other
 * variant (the server model is `extra=forbid`). Non-discriminant fields are
 * optional: server-managed identity (`id`/`revision`/`schema_version`) is
 * minted on create and preserved on overwrite. A field left unset takes the
 * server-side default where one exists — except `llm_profile_ref`, which is
 * required for the `openhands` variant (omitting it yields a 422).
 */
export type AgentProfileSaveInput =
  | ({ agent_kind: 'openhands' } & Partial<Omit<OpenHandsAgentProfile, 'agent_kind'>>)
  | ({ agent_kind: 'acp' } & Partial<Omit<ACPAgentProfile, 'agent_kind'>>);

// ── Summary projection (list endpoint) ──────────────────────────────────────

/** Lightweight summary returned by the list endpoint. */
export interface AgentProfileSummary {
  id: string | null;
  name: string;
  agent_kind: AgentKind;
  revision: number | null;
  llm_profile_ref: string | null;
  available_llm_profile_refs?: string[] | 'all' | null;
  mcp_server_refs: string[] | null;
}

// ── Materialize diagnostics ──────────────────────────────────────────────────

/**
 * Dry-run resolve report returned by `POST /api/agent-profiles/{name}/materialize`.
 * Mirrors `openhands.sdk.profiles.resolver.AgentProfileDiagnostics` field-for-field.
 *
 * Dangling references are reported here (valid=false) rather than as HTTP errors.
 */
export interface AgentProfileDiagnostics {
  agent_kind: AgentKind;
  valid: boolean;
  errors: string[];

  /** Secret scope; `null` = unrestricted. */
  secret_refs?: string[] | null;
  /** Built-in integration scope; `null` = unrestricted. */
  integration_refs?: string[] | null;

  // OpenHands LLM reference.
  llm_profile_ref: string | null;
  dangling_llm_profile_refs?: string[];
  llm_profile_resolved: boolean;
  llm_api_key_set: boolean;

  // MCP composition (both variants).
  mcp_server_refs: string[] | null;
  /** MCP config keys the launch would expose. */
  resolved_mcp_config_keys?: string[];
  dangling_mcp_server_refs: string[];

  // Skill selection (OpenHands only): public allow-list, deny-list, and resolved skills.
  public_skills?: string[] | null;
  disabled_skills?: string[];
  resolved_skills?: string[];

  /** Selected tools the runtime cannot run. */
  unusable_tools?: string[];

  // ACP provider credential channels (ACP variant only).
  acp_api_key_secret_name: string | null;
  acp_base_url_secret_name: string | null;
  acp_file_secret_names: string[];

  // Meta-profile routing (OpenHands only).
  meta_profile_ref?: string | null;
  dangling_meta_profile_ref?: string | null;
  dangling_meta_profile_llm_refs?: string[];

  // Redacted resolved settings, present iff valid.
  resolved_settings: Record<string, unknown> | null;
}

// ── Launch provenance ──────────────────────────────────────────────────────

/** Mirrors `openhands.sdk.profiles.agent_profile.LaunchedAgentProfile`. */
export interface LaunchedAgentProfile {
  agent_profile_id: string;
  revision: number;
  /** Launch-time secret allow-list, also enforced on resume. */
  secret_refs?: string[] | null;
  /** Launch-time built-in integration allow-list; `null` = unrestricted. */
  integration_refs?: string[] | null;
}

/**
 * Provenance snapshot recorded when a profile launches a conversation.
 * @deprecated Use LaunchedAgentProfile, which mirrors the server payload.
 *
 * Stored on the conversation so clients can identify which profile is current
 * without fragile settings-comparison. See epic #3713.
 */
export interface LaunchedProfile {
  /** Stable id of the profile that launched the conversation. */
  profile_id: string;
  /** Revision of the profile at launch time. */
  revision: number;
}
