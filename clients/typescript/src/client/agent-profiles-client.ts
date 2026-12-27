import { HttpClient, type FetchLike, type CallOptions } from './http-client';
import type { ApiKeyProvider, AuthScheme } from './credentials';
import type {
  AgentProfile,
  AgentProfileDiagnostics,
  AgentProfileSaveInput,
  AgentProfileSummary,
} from '../models/agent-profile';
import type { ExposeSecretsMode } from '../models/api';

export interface AgentProfilesClientOptions {
  host: string;
  apiKey?: string;
  apiKeyProvider?: ApiKeyProvider;
  authScheme?: AuthScheme;
  /** Sends every HTTP request. Defaults to the global `fetch`. */
  fetch?: FetchLike;
  timeout?: number;
}

export interface GetAgentProfileOptions {
  /**
   * Controls server-side `skills[].mcp_tools` secret exposure via
   * `X-Expose-Secrets`:
   * - `"encrypted"`: Fernet-encrypted values (safe for frontend round-trip)
   * - `"plaintext"`: raw secret values (backend clients only)
   * - omitted: values are masked/redacted
   */
  exposeSecrets?: ExposeSecretsMode;
}

export interface AgentProfileListResponse {
  profiles: AgentProfileSummary[];
  active_agent_profile_id: string | null;
}

export interface AgentProfileDetailResponse {
  name: string;
  profile: AgentProfile;
}

export interface AgentProfileMutationResponse {
  name: string;
  message: string;
}

export interface ActivateAgentProfileResponse {
  id: string;
  message: string;
  /** Always false — activation is pointer-only (does not write agent_settings). */
  agent_settings_applied: boolean;
}

/**
 * Client for the agent-server `/api/agent-profiles` endpoints.
 *
 * Mirrors `agent_profiles_router.py` in the OpenHands agent-server:
 * - Create/save is `POST /api/agent-profiles/{name}` (returns 201), with the
 *   path `name` authoritative over any `name` in the body. `POST` on the
 *   `/api/agent-profiles` collection is not offered (returns 405).
 * - `delete` is idempotent — a missing name resolves 200, not 404.
 * - `materialize` returns 404 when the named profile does not exist (unless a
 *   draft body is supplied to preview), and never raises on dangling LLM/MCP
 *   refs; they are reported in the response body (`valid: false`,
 *   `dangling_mcp_server_refs`), not as a 4xx.
 *
 * Error status codes surfaced via `HttpError.status`:
 * - 404: profile not found (get/rename/activate/materialize without draft)
 * - 409: profile limit exceeded or case-only name collision (save), or
 *   `new_name` already exists (rename)
 * - 422: validation error (save/materialize)
 */
export class AgentProfilesClient {
  public readonly host: string;
  public readonly apiKey?: string;
  private readonly client: HttpClient;

  constructor(options: AgentProfilesClientOptions) {
    this.host = options.host.replace(/\/$/, '');
    this.apiKey = options.apiKey;
    this.client = new HttpClient({
      baseUrl: this.host,
      apiKey: this.apiKey,
      apiKeyProvider: options.apiKeyProvider,
      authScheme: options.authScheme,
      fetch: options.fetch,
      timeout: options.timeout ?? 60000,
    });
  }

  async listAgentProfiles(callOptions?: CallOptions): Promise<AgentProfileListResponse> {
    const response = await this.client.get<AgentProfileListResponse>(
      '/api/agent-profiles',
      callOptions
    );
    return response.data;
  }

  async getAgentProfile(
    name: string,
    options: GetAgentProfileOptions = {},
    callOptions?: CallOptions
  ): Promise<AgentProfileDetailResponse> {
    const headers: Record<string, string> = {};
    if (options.exposeSecrets) {
      headers['X-Expose-Secrets'] = options.exposeSecrets;
    }
    const response = await this.client.get<AgentProfileDetailResponse>(
      `/api/agent-profiles/${encodeURIComponent(name)}`,
      { headers, ...callOptions }
    );
    return response.data;
  }

  /**
   * Create or overwrite an agent profile via `POST /api/agent-profiles/{name}`
   * (returns 201). `POST` on `/api/agent-profiles` (the collection) is not
   * offered. The path `name` is authoritative and overrides any `name` in
   * `profile`. Returns 409 on the profile limit or a case-only name collision,
   * and 422 on schema validation errors.
   */
  async saveAgentProfile(
    name: string,
    profile: AgentProfileSaveInput,
    callOptions?: CallOptions
  ): Promise<AgentProfileMutationResponse> {
    const response = await this.client.post<AgentProfileMutationResponse>(
      `/api/agent-profiles/${encodeURIComponent(name)}`,
      profile,
      callOptions
    );
    return response.data;
  }

  /**
   * Delete a stored profile via `DELETE /api/agent-profiles/{name}`.
   * Idempotent: returns 200 even when the named profile does not exist.
   */
  async deleteAgentProfile(
    name: string,
    callOptions?: CallOptions
  ): Promise<AgentProfileMutationResponse> {
    const response = await this.client.delete<AgentProfileMutationResponse>(
      `/api/agent-profiles/${encodeURIComponent(name)}`,
      callOptions
    );
    return response.data;
  }

  async renameAgentProfile(
    name: string,
    newName: string,
    callOptions?: CallOptions
  ): Promise<AgentProfileMutationResponse> {
    const response = await this.client.post<AgentProfileMutationResponse>(
      `/api/agent-profiles/${encodeURIComponent(name)}/rename`,
      { new_name: newName },
      callOptions
    );
    return response.data;
  }

  /**
   * Activate a profile by its stable UUID.
   * Pointer-only — does NOT write `agent_settings`.
   *
   * @param profileId  The stable `id` UUID of the profile to activate.
   */
  async activateAgentProfile(
    profileId: string,
    callOptions?: CallOptions
  ): Promise<ActivateAgentProfileResponse> {
    const response = await this.client.post<ActivateAgentProfileResponse>(
      `/api/agent-profiles/${encodeURIComponent(profileId)}/activate`,
      {},
      callOptions
    );
    return response.data;
  }

  /**
   * Dry-run resolve a profile's LLM/MCP references via
   * `POST /api/agent-profiles/{name}/materialize`.
   *
   * Evaluates the stored profile `name` — returning 404 when the named profile
   * does not exist — or previews an unsaved `draft` body when supplied.
   * Returns an {@link AgentProfileDiagnostics} report; never raises on
   * dangling refs — those appear in the body with `valid: false`.
   *
   * @param name  Profile name (path slug, not the UUID).
   * @param draft  Unsaved profile to resolve instead of the stored one; validated like a save.
   */
  async materializeAgentProfile(
    name: string,
    draft?: AgentProfileSaveInput,
    callOptions?: CallOptions
  ): Promise<AgentProfileDiagnostics> {
    const response = await this.client.post<AgentProfileDiagnostics>(
      `/api/agent-profiles/${encodeURIComponent(name)}/materialize`,
      draft ? { profile: draft } : {},
      callOptions
    );
    return response.data;
  }

  close(): void {
    this.client.close();
  }
}
