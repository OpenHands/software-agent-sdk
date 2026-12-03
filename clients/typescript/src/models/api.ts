/**
 * Models for auxiliary Agent Server APIs.
 */

import type { HookConfig } from '../hooks';
import type { LLM } from '../types/base';
import type { CanvasExtensionManifest } from '../generated/agent-server-schema';
import type { MCPServer as McpSettingsServer } from './mcp-settings';

export interface AliveStatus {
  status: string;
}

export interface HealthStatus {
  status: string;
}

export interface ReadyStatus {
  status: string;
  message?: string;
}

export interface ProvidersResponse {
  providers: string[];
}

export interface ModelsResponse {
  models: string[];
}

export interface VerifiedModelsResponse {
  models: Record<string, string[]>;
}

export interface LLMSubscriptionStatusResponse {
  vendor: string;
  connected: boolean;
  account_email: string | null;
  expires_at: number | null;
}

export interface LLMSubscriptionDeviceStartResponse {
  device_code: string;
  user_code: string;
  verification_uri: string;
  verification_uri_complete: string | null;
  expires_at: number;
  interval_seconds: number;
}

export interface LLMSubscriptionDevicePollRequest {
  device_code: string;
}

export interface LLMSubscriptionModelsResponse {
  vendor: string;
  models: string[];
}

export interface SettingsSchema {
  model_name: string;
  sections: Array<Record<string, unknown>>;
}

export interface ExposedUrl {
  name: string;
  url: string;
  port: number;
}

export interface OrgConfig {
  repository: string;
  provider: string;
  org_repo_url: string;
  org_name: string;
}

export interface SandboxConfig {
  exposed_urls: ExposedUrl[];
}

export interface SkillsRequest {
  load_public?: boolean;
  load_user?: boolean;
  load_project?: boolean;
  load_org?: boolean;
  marketplace_path?: string | null;
  project_dir?: string | null;
  sandbox_config?: SandboxConfig | null;
}

export interface SkillInfo {
  name: string;
  type: 'repo' | 'knowledge' | 'agentskills';
  content: string;
  triggers: string[];
  paths?: string[];
  source?: string | null;
  description?: string | null;
  is_agentskills_format?: boolean;
}

export interface SkillsResponse {
  skills: SkillInfo[];
  sources: Record<string, number>;
}

export interface SyncResponse {
  status: 'success' | 'error';
  message: string;
}

export interface InstallSkillRequest {
  source: string;
  force?: boolean;
  ref?: string | null;
  repo_path?: string | null;
}

export interface InstalledSkillInfo {
  name: string;
  version?: string | null;
  description?: string | null;
  enabled: boolean;
  source?: string | null;
  installed_at?: string | null;
  install_path?: string | null;
}

export interface InstalledSkillSummary {
  name: string;
  version?: string | null;
  enabled: boolean;
}

export interface InstalledSkillsResponse {
  skills: InstalledSkillSummary[];
}

export interface ToggleSkillResponse {
  name: string;
  enabled: boolean;
}

export interface SkillActionResponse {
  message: string;
}

export interface RefreshSkillResponse {
  message: string;
  skill: InstalledSkillSummary;
}

export interface MarketplaceSkill {
  name: string;
  description: string;
  source: string;
  installed: boolean;
}

export interface MarketplaceResponse {
  skills: MarketplaceSkill[];
}

/**
 * Sub-agents: the catalog of file-based and built-in delegate agents available
 * to a workspace, served by the agent-server's read-only `POST /api/sub-agents`
 * (mirrors `POST /api/skills`). "Sub-agents" are the delegate agents distinct
 * from the top-level agent and from `agent-profiles`.
 */

/** Scope where a sub-agent was discovered (server `AgentDefinitionLevel`). */
export type SubAgentLevel = 'project' | 'user' | 'builtin' | 'plugin' | 'programmatic';

export interface SubAgentsRequest {
  /** Load user agents from `~/.agents/agents` and `~/.openhands/agents`. */
  load_user?: boolean;
  /** Load project agents from the workspace. */
  load_project?: boolean;
  /** Load SDK built-in agents (general-purpose, code-explorer, ...). */
  load_builtin?: boolean;
  /** Workspace directory path for project agents. */
  project_dir?: string | null;
}

/**
 * Lossless view of a server `AgentDefinition`: every frontmatter field plus the
 * discovered `level`/`source`, an `is_builtin` flag, and the inline
 * `system_prompt` (Markdown body) so a detail view needs no extra fetch.
 */
export interface SubAgentInfo {
  name: string;
  description: string;
  model: string;
  color: string | null;
  tools: string[];
  skills: string[];
  system_prompt: string;
  when_to_use_examples: string[];
  permission_mode: string | null;
  max_iteration_per_run: number | null;
  max_budget_per_run: number | null;
  mcp_servers: Record<string, unknown> | null;
  profile_store_dir: string | null;
  hooks: HookConfig | null;
  /** Context condenser spec (opaque discriminated union), or null for default. */
  condenser: unknown;
  metadata: Record<string, unknown>;
  level: SubAgentLevel | null;
  source: string | null;
  is_builtin: boolean;
}

export interface SubAgentsResponse {
  agents: SubAgentInfo[];
}

export interface MarketplacePlugin {
  name: string;
  description: string | null;
  source: string;
  ref?: string | null;
  repo_path?: string | null;
  installed: boolean;
}

export interface MarketplaceCatalogResponse {
  plugins: MarketplacePlugin[];
}

/** Who registered a marketplace; narrower scopes only add names. */
export type MarketplaceScope = 'instance' | 'org' | 'personal';

export type MarketplaceCatalogKind = 'skill' | 'plugin' | 'mcp' | 'app' | 'automation';

/** A marketplace as `GET /api/marketplaces` lists it. */
export interface MarketplaceSource {
  name: string;
  source: string;
  ref: string | null;
  repo_path: string | null;
  scope: MarketplaceScope;
  /** Entries that run code may only be installed from a trusted source. */
  trusted: boolean;
  auto_load: boolean | string[];
  /** Name of the secret holding the repository token; never its value. */
  token_secret: string | null;
  is_default: boolean;
  resolved_ref: string | null;
  last_refreshed_at: string | null;
  /** Entries per kind in the last fetched catalog; empty before the first fetch. */
  counts: Partial<Record<MarketplaceCatalogKind, number>>;
  error_count: number;
}

export interface MarketplaceInstallSource {
  source: string;
  ref: string | null;
  repo_path: string | null;
}

export interface MarketplaceCatalogEntry {
  /** `kind:name@marketplace` */
  id: string;
  kind: MarketplaceCatalogKind;
  name: string;
  marketplace: string;
  title: string;
  description: string | null;
  tags: string[];
  version: string | null;
  /** Installing or loading it brings content that runs on the host. */
  runs_code: boolean;
  install_source: MarketplaceInstallSource | null;
  /** Automation templates: integration ids they need connected. */
  requires: string[];
  /** MCP servers, Apps and templates: their catalog JSON, unchanged. */
  manifest: Record<string, unknown> | null;
  /**
   * Whether it is installed on this server. `other_source`: something of the
   * same kind and name was installed from another repository. `null` for
   * automation templates, which the automation service sets up.
   */
  install_state: MarketplaceInstallState | null;
  /** Source of the installed copy when `install_state` is `other_source`. */
  installed_from: string | null;
}

export type MarketplaceInstallState = 'installed' | 'other_source' | 'not_installed';

export interface MarketplaceCatalogError {
  marketplace: string;
  /** Any kind the repository declares, including ones this server does not read. */
  kind: string | null;
  /** Entry name or file; null when the whole marketplace failed. */
  entry: string | null;
  message: string;
}

export interface CombinedMarketplaceCatalog {
  marketplaces: MarketplaceSource[];
  entries: MarketplaceCatalogEntry[];
  errors: MarketplaceCatalogError[];
}

export interface AddMarketplaceRequest {
  name?: string;
  source: string;
  ref?: string | null;
  repo_path?: string | null;
  trusted?: boolean;
  auto_load?: boolean | string[];
  token_secret?: string | null;
}

export interface UpdateMarketplaceRequest {
  trusted?: boolean;
  auto_load?: boolean | string[];
}

/** Automation templates are set up through the automation service instead. */
export type MarketplaceInstallKind = 'skill' | 'plugin' | 'app' | 'mcp';

export interface InstallMarketplaceEntryRequest {
  kind: MarketplaceInstallKind;
  name: string;
  /** Replace a skill, plugin or App installed under the same name. */
  force?: boolean;
  /** MCP only: the key to store the server under. */
  settings_key?: string;
  /** MCP only: the server configured from the entry's connection options. */
  mcp_server?: McpSettingsServer;
}

export interface InstalledAppInfo {
  name: string;
  version: string;
  description: string;
  enabled: boolean;
  source: string;
  requested_ref: string | null;
  resolved_ref: string | null;
  repo_path: string | null;
  installed_at: string;
  install_path: string;
  manifest: CanvasExtensionManifest | null;
}

/** The field matching `kind` is set: `settings_key` for an MCP server. */
export interface InstallMarketplaceEntryResponse {
  kind: MarketplaceInstallKind;
  skill: InstalledSkillInfo | null;
  plugin: InstalledPluginInfo | null;
  app: InstalledAppInfo | null;
  settings_key: string | null;
}

export interface PluginsRequest {
  load_user?: boolean;
  load_project?: boolean;
  project_dir?: string | null;
}

export interface PluginInfo {
  name: string;
  version: string;
  description: string;
}

export interface PluginsResponse {
  plugins: PluginInfo[];
}

export interface InstallPluginRequest {
  source: string;
  ref?: string | null;
  repo_path?: string | null;
  force?: boolean;
}

export interface InstalledPluginInfo {
  name: string;
  version: string;
  description: string;
  enabled: boolean;
  source: string;
  resolved_ref?: string | null;
  repo_path?: string | null;
  installed_at: string;
  install_path: string;
}

export interface InstalledPluginsResponse {
  plugins: InstalledPluginInfo[];
}

export interface TogglePluginResponse {
  name: string;
  enabled: boolean;
}

export interface PluginActionResponse {
  message: string;
}

export interface RefreshPluginResponse {
  message: string;
  plugin: InstalledPluginInfo;
}

export interface VSCodeUrlResponse {
  url: string | null;
}

export interface VSCodeStatusResponse {
  running: boolean;
  enabled: boolean;
  message?: string;
}

export interface ProfileInfo {
  name: string;
  model: string | null;
  base_url: string | null;
  api_key_set: boolean;
}

export interface ProfileListResponse {
  profiles: ProfileInfo[];
  active_profile: string | null;
}

export interface ProfileDetailResponse {
  name: string;
  config: Record<string, unknown>;
  api_key_set: boolean;
}

export interface ProfileMutationResponse {
  name: string;
  message: string;
}

export interface ActivateProfileResponse {
  name: string;
  message: string;
  llm_applied: boolean;
}

export interface SaveProfileRequest {
  llm: LLM;
  include_secrets?: boolean;
}

/**
 * Structured error from the LLM pre-flight validation endpoint
 * (``POST /api/profiles/{name}/validate``). ``type`` carries the SDK's typed
 * LLM exception class name (e.g. ``LLMAuthenticationError``,
 * ``LLMBadRequestError``) and ``message`` the human-readable detail.
 */
export interface ValidateProfileError {
  type: string;
  message: string;
}

/**
 * Result of an LLM pre-flight check. ``valid`` is ``false`` with an ``error``
 * detail when the submitted LLM configuration is rejected (invalid model,
 * missing provider prefix, bad base URL, invalid API key); transient
 * rate-limit/timeout responses are reported as ``valid: true`` with no error.
 */
export interface ValidateProfileResponse {
  valid: boolean;
  error?: ValidateProfileError | null;
}

export interface RenameProfileRequest {
  new_name: string;
}

/**
 * Meta-profiles: declarative model-routing configurations consumed by the
 * ``route_task_to_model`` tool (agent-server ``/api/meta-profiles``).
 *
 * Every model reference (``classifier_model`` and each class's ``model``) is
 * the name of a saved LLM profile, not a raw model string. Direct-routing
 * meta-profiles set ``prompt_template`` (rendered with ``{{ instance_text }}``
 * and optional ``{{ model_table }}``) instead of ``classes``; the two modes are
 * mutually exclusive.
 */
export interface MetaProfileClass {
  description: string;
  /** Name of the saved LLM profile to switch to for this class. */
  model: string;
}

export interface MetaProfile {
  /** Name of the saved LLM profile used to classify the task. */
  classifier_model: string;
  /** Ordered list of task classes and their target profiles (structured mode). */
  classes?: MetaProfileClass[];
  /** Direct-routing prompt template; must include ``{{ instance_text }}``. */
  prompt_template?: string | null;
  /** Text inserted into ``{{ model_table }}`` for direct-routing prompts. */
  model_table?: string | null;
}

export interface MetaProfileInfo {
  name: string;
  classifier_model: string | null;
  num_classes: number;
}

export interface MetaProfileListResponse {
  meta_profiles: MetaProfileInfo[];
  active_meta_profile: string | null;
}

export interface MetaProfileDetailResponse {
  name: string;
  config: MetaProfile;
}

export interface MetaProfileMutationResponse {
  name: string;
  message: string;
}

export interface ActivateMetaProfileResponse {
  name: string;
  message: string;
  /** False when the agent settings cannot route (e.g. ACP), so nothing was activated. */
  applied?: boolean;
}

export type ExposeSecretsMode = 'encrypted' | 'plaintext';

export type SettingsValue = unknown;

export interface SettingsApiResponse {
  agent_settings: Record<string, SettingsValue>;
  conversation_settings: Record<string, SettingsValue>;
  llm_api_key_is_set: boolean;
  [key: string]: unknown;
}

export interface SettingsUpdateRequest {
  agent_settings_diff?: Record<string, SettingsValue>;
  conversation_settings_diff?: Record<string, SettingsValue>;
  [key: string]: unknown;
}

export interface SecretInfo {
  name: string;
  description?: string;
  scope?: string | null;
  scope_description?: string | null;
}

export interface SecretsListResponse {
  secrets: SecretInfo[];
}

export interface UpsertSecretRequest {
  name: string;
  value: string;
  description?: string;
}

export interface UpsertSecretResponse {
  name: string;
  description?: string;
}

export interface DeleteSecretResponse {
  deleted: boolean;
}

export interface GitProviderRepository {
  id: string;
  full_name: string;
  git_provider: string;
  is_public: boolean;
  stargazers_count?: number | null;
  pushed_at?: string | null;
  main_branch?: string | null;
}

export interface GitProviderRepositoryPage {
  items: GitProviderRepository[];
  next_page_id: string | null;
  missing_token: boolean;
}

export type SecretValueResponse = string;

export interface FileSubdirectoryEntry {
  name: string;
  path: string;
}

export interface FileSubdirectoryPage {
  items: FileSubdirectoryEntry[];
  next_page_id: string | null;
}

export interface FileBrowserEntry {
  label: string;
  path: string;
}

export interface FileHomeResponse {
  home: string;
  favorites?: FileBrowserEntry[];
  locations?: FileBrowserEntry[];
}

export interface FileHomeOptions {
  /** Include hidden top-level directories in the response's `favorites`. */
  includeHidden?: boolean;
}

export interface FileSearchSubdirsOptions {
  pageId?: string | null;
  limit?: number;
  /** Include hidden subdirectories (names starting with '.'). */
  includeHidden?: boolean;
}

export interface HooksRequest {
  project_dir?: string | null;
  /** Read `<project_dir>/.openhands/hooks.json` (default true). */
  load_project_hooks?: boolean;
  /** Read the user's `~/.openhands/hooks.json` (default true). */
  load_user_hooks?: boolean;
}

export interface HooksResponse {
  hook_config?: HookConfig | null;
}

/** @deprecated Use `AgentServerMCPTestRequest["server"]` for MCP test payloads. */
export interface StdioMCPServerSpec {
  type: 'stdio';
  command: string;
  args?: string[];
  env?: Record<string, string>;
  cwd?: string | null;
}

export type RemoteMCPServerType = 'http' | 'shttp' | 'streamable-http' | 'sse';

/** @deprecated Use `AgentServerMCPTestRequest["server"]` for MCP test payloads. */
export interface RemoteMCPServerSpec {
  type: RemoteMCPServerType;
  url: string;
  headers?: Record<string, string>;
  /** @deprecated Use the tagged `auth` credential instead. */
  api_key?: string | null;
  auth?: MCPAuthCredential | null;
  timeout?: number | null;
  sse_read_timeout?: number | null;
  keep_alive?: boolean | null;
}

export type MCPTransport = 'stdio' | 'http' | 'sse' | 'streamable-http';

export type MCPOAuthClientAuthMethod =
  'none' | 'client_secret_post' | 'client_secret_basic' | 'private_key_jwt';

export type MCPJsonValue =
  boolean | number | string | null | MCPJsonValue[] | { [key: string]: MCPJsonValue };

export interface MCPOAuthAuthentication {
  type: 'oauth';
  client_auth_method?: MCPOAuthClientAuthMethod | null;
  scopes?: string | string[] | null;
  client_name?: string | null;
  client_metadata_url?: string | null;
  client_id?: string | null;
  client_secret?: string | null;
  additional_client_metadata?: Record<string, MCPJsonValue> | null;
}

export interface MCPOAuthState {
  tokens?: Record<string, MCPJsonValue> | null;
  client_info?: Record<string, MCPJsonValue> | null;
  token_expires_at?: number | null;
}

export type MCPAuthCredential =
  | { strategy: 'none' }
  | { strategy: 'api_key'; value?: string | null; header_name?: string | null }
  | { strategy: 'bearer'; value?: string | null }
  | { strategy: 'basic'; username: string; password?: string | null }
  | { strategy: 'header'; headers?: Record<string, string> | null }
  | {
      strategy: 'oauth2';
      authentication?: MCPOAuthAuthentication | null;
      state?: MCPOAuthState | null;
    };

export interface MCPServer {
  url?: string | null;
  transport?: MCPTransport | null;
  command?: string | null;
  args?: string[] | null;
  env?: Record<string, string> | null;
  cwd?: string | null;
  description?: string | null;
  icon?: string | null;
  timeout?: number | null;
  sse_read_timeout?: number | null;
  keep_alive?: boolean | null;
  headers?: Record<string, string> | null;
  auth?: MCPAuthCredential | null;
  /**
   * Whether the server is exposed to the agent. A disabled server stays fully
   * configured -- secrets included -- but is skipped when MCP tools are created
   * and when servers are forwarded to an ACP subprocess. Defaults to true.
   */
  enabled?: boolean | null;
}

/** @deprecated Use `AgentServerMCPTestRequest["server"]` for MCP test payloads. */
export type MCPServerSpec = StdioMCPServerSpec | RemoteMCPServerSpec | MCPServer;

/** @deprecated Use `AgentServerMCPToolCall`. */
export interface MCPToolCallSpec {
  name: string;
  arguments?: Record<string, unknown>;
}

/** @deprecated Use `AgentServerMCPTestRequest`. */
export interface MCPTestRequest {
  server: MCPServerSpec;
  name?: string;
  timeout?: number;
  tool_call?: MCPToolCallSpec | null;
}

/** @deprecated Use `AgentServerMCPToolCallResult`. */
export interface MCPToolCallResult {
  is_error: boolean;
  text: string;
}

export interface MCPTestSuccess {
  ok: true;
  tools: string[];
  tool_result?: MCPToolCallResult | null;
  resolved_mcp_servers?: Record<string, unknown>[] | null;
  oauth_state?: MCPOAuthState | null;
}

export type MCPTestFailureKind = 'timeout' | 'connection' | 'unknown';

export interface MCPTestFailure {
  ok: false;
  error: string;
  error_kind: MCPTestFailureKind;
}

/** @deprecated Use `AgentServerMCPTestResponse`. */
export type MCPTestResponse = MCPTestSuccess | MCPTestFailure;

/** @deprecated Use `AgentServerMCPStartOAuthResponse`. */
export interface MCPOAuthStartResponse {
  ok: boolean;
  job_id?: string | null;
  authorization_url?: string | null;
  error?: string | null;
  error_kind?: MCPTestFailureKind | null;
}

export type MCPOAuthProbeStatus = 'pending' | 'authorizing' | 'succeeded' | 'failed';

/** @deprecated Use `AgentServerMCPOAuthStatusResponse`. */
export interface MCPOAuthStatusResponse {
  ok: boolean;
  status: MCPOAuthProbeStatus;
  job_id: string;
  authorization_url?: string | null;
  callback_ready?: boolean;
  tools?: string[] | null;
  tool_result?: MCPToolCallResult | null;
  oauth_state?: MCPOAuthState | null;
  error?: string | null;
  error_kind?: MCPTestFailureKind | null;
}

/** @deprecated Use `AgentServerMCPOAuthCallbackRequest`. */
export interface MCPOAuthCallbackRequest {
  callback_url: string;
}

export interface SharedConversation {
  id: string;
  created_by_user_id: string | null;
  selected_repository: string | null;
  selected_branch: string | null;
  git_provider: string | null;
  title: string | null;
  pr_number: number[];
  llm_model: string | null;
  metrics: unknown | null;
  parent_conversation_id: string | null;
  sub_conversation_ids: string[];
  created_at: string;
  updated_at: string;
  [key: string]: unknown;
}

export interface EventPage<TEvent = unknown> {
  items: TEvent[];
  next_page_id: string | null;
}
