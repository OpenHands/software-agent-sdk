import { HttpClient, type FetchLike, type CallOptions } from './http-client';
import type { ApiKeyProvider, AuthScheme } from './credentials';
import type {
  ExposeSecretsMode as ApiExposeSecretsMode,
  ProfileDetailResponse,
  ProfileInfo,
  ProfileListResponse,
  ProfileMutationResponse,
  SaveProfileRequest,
  SettingsUpdateRequest as LegacySettingsUpdateRequest,
  SecretValueResponse,
  SecretsListResponse,
  UpsertSecretRequest,
  UpsertSecretResponse,
  DeleteSecretResponse,
} from '../models/api';
import type {
  AgentServerConversationSettingsSchema,
  AgentServerSettingsPatchRequest,
  AgentServerSettingsPatchResponse,
  AgentServerSettingsResponse,
  AgentServerSettingsSchema,
} from '../models/agent-server-api';
import type { MCPServer, MCPServerPatch } from '../models/mcp-settings';

/** An experimental feature and whether it is on (`GET /api/settings/experimental`). */
export interface ExperimentalFeature {
  key: string;
  label: string;
  description: string;
  enabled: boolean;
}

export interface SettingsClientOptions {
  host: string;
  apiKey?: string;
  apiKeyProvider?: ApiKeyProvider;
  authScheme?: AuthScheme;
  /** Sends every HTTP request. Defaults to the global `fetch`. */
  fetch?: FetchLike;
  timeout?: number;
}

export type ExposeSecretsMode = ApiExposeSecretsMode;
export type LLMProfileSummary = ProfileInfo;
export type LLMProfileListResponse = ProfileListResponse;
export type LLMProfileDetailResponse = ProfileDetailResponse;
export type SaveLLMProfileRequest = SaveProfileRequest;
export type LLMProfileMutationResponse = ProfileMutationResponse;

export class SettingsClient {
  public readonly host: string;
  public readonly apiKey?: string;
  private readonly client: HttpClient;

  constructor(options: SettingsClientOptions) {
    this.host = options.host.replace(/\/$/, '');
    this.apiKey = options.apiKey;
    this.client = new HttpClient({
      baseUrl: this.host,
      apiKey: this.apiKey,
      apiKeyProvider: options.apiKeyProvider,
      authScheme: options.authScheme,
      fetch: options.fetch,
      timeout: options.timeout || 60000,
    });
  }

  /** List the experimental features the user can turn on or off, and whether each is on. */
  async listExperimentalFeatures(callOptions?: CallOptions): Promise<ExperimentalFeature[]> {
    const response = await this.client.get<ExperimentalFeature[]>(
      '/api/settings/experimental',
      callOptions
    );
    return response.data;
  }

  /** Turn one experimental feature on or off. An unknown key is a 404. */
  async updateExperimentalFeature(
    key: string,
    enabled: boolean,
    callOptions?: CallOptions
  ): Promise<ExperimentalFeature> {
    const response = await this.client.patch<ExperimentalFeature>(
      `/api/settings/experimental/${encodeURIComponent(key)}`,
      { enabled },
      callOptions
    );
    return response.data;
  }

  async getAgentSchema(callOptions?: CallOptions): Promise<AgentServerSettingsSchema> {
    const response = await this.client.get<AgentServerSettingsSchema>(
      '/api/settings/agent-schema',
      callOptions
    );
    return response.data;
  }

  async getSettings(
    options: { exposeSecrets?: ExposeSecretsMode } = {},
    callOptions?: CallOptions
  ): Promise<AgentServerSettingsResponse> {
    const response = await this.client.get<AgentServerSettingsResponse>('/api/settings', {
      headers: options.exposeSecrets ? { 'X-Expose-Secrets': options.exposeSecrets } : undefined,
      ...callOptions,
    });
    return response.data;
  }

  /**
   * @deprecated Pass `AgentServerSettingsPatchRequest` for generated
   * contract checking. This overload keeps existing extension-shaped callers
   * source compatible while they migrate.
   */
  async updateSettings(
    request: LegacySettingsUpdateRequest
  ): Promise<AgentServerSettingsPatchResponse>;
  async updateSettings(
    request: AgentServerSettingsPatchRequest
  ): Promise<AgentServerSettingsPatchResponse>;
  async updateSettings(
    request: LegacySettingsUpdateRequest | AgentServerSettingsPatchRequest,
    callOptions?: CallOptions
  ): Promise<AgentServerSettingsPatchResponse> {
    const response = await this.client.patch<AgentServerSettingsPatchResponse>(
      '/api/settings',
      request,
      callOptions
    );
    return response.data;
  }

  /** Create one named MCP server without reading or resending the catalog. */
  async createMcpServer(
    settingsKey: string,
    server: MCPServer,
    callOptions?: CallOptions
  ): Promise<AgentServerSettingsPatchResponse> {
    const response = await this.client.post<AgentServerSettingsPatchResponse>(
      `/api/settings/mcp/${encodeURIComponent(settingsKey)}`,
      server,
      callOptions
    );
    return response.data;
  }

  /** Sparsely update one existing named MCP server. */
  async patchMcpServer(
    settingsKey: string,
    patch: MCPServerPatch,
    callOptions?: CallOptions
  ): Promise<AgentServerSettingsPatchResponse> {
    const response = await this.client.patch<AgentServerSettingsPatchResponse>(
      `/api/settings/mcp/${encodeURIComponent(settingsKey)}`,
      patch,
      callOptions
    );
    return response.data;
  }

  /** Delete one existing named MCP server. */
  async deleteMcpServer(
    settingsKey: string,
    callOptions?: CallOptions
  ): Promise<AgentServerSettingsPatchResponse> {
    const response = await this.client.delete<AgentServerSettingsPatchResponse>(
      `/api/settings/mcp/${encodeURIComponent(settingsKey)}`,
      callOptions
    );
    return response.data;
  }

  async listSecrets(
    options: { agentProfileId?: string } = {},
    callOptions?: CallOptions
  ): Promise<SecretsListResponse> {
    const response = await this.client.get<SecretsListResponse>('/api/settings/secrets', {
      params: options.agentProfileId ? { agent_profile_id: options.agentProfileId } : undefined,
      ...callOptions,
    });
    return response.data;
  }

  async upsertSecret(
    request: UpsertSecretRequest,
    callOptions?: CallOptions
  ): Promise<UpsertSecretResponse> {
    const response = await this.client.put<UpsertSecretResponse>(
      '/api/settings/secrets',
      request,
      callOptions
    );
    return response.data;
  }

  async getSecret(name: string, callOptions?: CallOptions): Promise<SecretValueResponse> {
    const response = await this.client.get<SecretValueResponse>(
      `/api/settings/secrets/${encodeURIComponent(name)}`,
      { responseType: 'text', ...callOptions }
    );
    return response.data;
  }

  async deleteSecret(name: string, callOptions?: CallOptions): Promise<DeleteSecretResponse> {
    const response = await this.client.delete<DeleteSecretResponse>(
      `/api/settings/secrets/${encodeURIComponent(name)}`,
      callOptions
    );
    return response.data;
  }

  async getConversationSchema(
    callOptions?: CallOptions
  ): Promise<AgentServerConversationSettingsSchema> {
    const response = await this.client.get<AgentServerConversationSettingsSchema>(
      '/api/settings/conversation-schema',
      callOptions
    );
    return response.data;
  }

  async listProfiles(callOptions?: CallOptions): Promise<LLMProfileListResponse> {
    const response = await this.client.get<LLMProfileListResponse>('/api/profiles', callOptions);
    return response.data;
  }

  async getProfile(
    name: string,
    options: { exposeSecrets?: ExposeSecretsMode } = {},
    callOptions?: CallOptions
  ): Promise<LLMProfileDetailResponse> {
    const response = await this.client.get<LLMProfileDetailResponse>(
      `/api/profiles/${encodeURIComponent(name)}`,
      {
        headers: options.exposeSecrets ? { 'X-Expose-Secrets': options.exposeSecrets } : undefined,
        ...callOptions,
      }
    );
    return response.data;
  }

  async saveProfile(
    name: string,
    request: SaveLLMProfileRequest,
    callOptions?: CallOptions
  ): Promise<LLMProfileMutationResponse> {
    const response = await this.client.post<LLMProfileMutationResponse>(
      `/api/profiles/${encodeURIComponent(name)}`,
      request,
      callOptions
    );
    return response.data;
  }

  async deleteProfile(
    name: string,
    callOptions?: CallOptions
  ): Promise<LLMProfileMutationResponse> {
    const response = await this.client.delete<LLMProfileMutationResponse>(
      `/api/profiles/${encodeURIComponent(name)}`,
      callOptions
    );
    return response.data;
  }

  async renameProfile(
    name: string,
    newName: string,
    callOptions?: CallOptions
  ): Promise<LLMProfileMutationResponse> {
    const response = await this.client.post<LLMProfileMutationResponse>(
      `/api/profiles/${encodeURIComponent(name)}/rename`,
      { new_name: newName },
      callOptions
    );
    return response.data;
  }

  close(): void {
    this.client.close();
  }
}
