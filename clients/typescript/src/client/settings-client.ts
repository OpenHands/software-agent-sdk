import { HttpClient } from './http-client';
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
      timeout: options.timeout || 60000,
    });
  }

  /** List the experimental features the user can turn on or off, and whether each is on. */
  async listExperimentalFeatures(): Promise<ExperimentalFeature[]> {
    const response = await this.client.get<ExperimentalFeature[]>('/api/settings/experimental');
    return response.data;
  }

  /** Turn one experimental feature on or off. An unknown key is a 404. */
  async updateExperimentalFeature(key: string, enabled: boolean): Promise<ExperimentalFeature> {
    const response = await this.client.patch<ExperimentalFeature>(
      `/api/settings/experimental/${encodeURIComponent(key)}`,
      { enabled }
    );
    return response.data;
  }

  async getAgentSchema(): Promise<AgentServerSettingsSchema> {
    const response = await this.client.get<AgentServerSettingsSchema>('/api/settings/agent-schema');
    return response.data;
  }

  async getSettings(
    options: { exposeSecrets?: ExposeSecretsMode } = {}
  ): Promise<AgentServerSettingsResponse> {
    const response = await this.client.get<AgentServerSettingsResponse>('/api/settings', {
      headers: options.exposeSecrets ? { 'X-Expose-Secrets': options.exposeSecrets } : undefined,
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
    request: LegacySettingsUpdateRequest | AgentServerSettingsPatchRequest
  ): Promise<AgentServerSettingsPatchResponse> {
    const response = await this.client.patch<AgentServerSettingsPatchResponse>(
      '/api/settings',
      request
    );
    return response.data;
  }

  /** Create one named MCP server without reading or resending the catalog. */
  async createMcpServer(
    settingsKey: string,
    server: MCPServer
  ): Promise<AgentServerSettingsPatchResponse> {
    const response = await this.client.post<AgentServerSettingsPatchResponse>(
      `/api/settings/mcp/${encodeURIComponent(settingsKey)}`,
      server
    );
    return response.data;
  }

  /** Sparsely update one existing named MCP server. */
  async patchMcpServer(
    settingsKey: string,
    patch: MCPServerPatch
  ): Promise<AgentServerSettingsPatchResponse> {
    const response = await this.client.patch<AgentServerSettingsPatchResponse>(
      `/api/settings/mcp/${encodeURIComponent(settingsKey)}`,
      patch
    );
    return response.data;
  }

  /** Delete one existing named MCP server. */
  async deleteMcpServer(settingsKey: string): Promise<AgentServerSettingsPatchResponse> {
    const response = await this.client.delete<AgentServerSettingsPatchResponse>(
      `/api/settings/mcp/${encodeURIComponent(settingsKey)}`
    );
    return response.data;
  }

  async listSecrets(options: { agentProfileId?: string } = {}): Promise<SecretsListResponse> {
    const response = await this.client.get<SecretsListResponse>('/api/settings/secrets', {
      params: options.agentProfileId ? { agent_profile_id: options.agentProfileId } : undefined,
    });
    return response.data;
  }

  async upsertSecret(request: UpsertSecretRequest): Promise<UpsertSecretResponse> {
    const response = await this.client.put<UpsertSecretResponse>('/api/settings/secrets', request);
    return response.data;
  }

  async getSecret(name: string): Promise<SecretValueResponse> {
    const response = await this.client.get<SecretValueResponse>(
      `/api/settings/secrets/${encodeURIComponent(name)}`,
      { responseType: 'text' }
    );
    return response.data;
  }

  async deleteSecret(name: string): Promise<DeleteSecretResponse> {
    const response = await this.client.delete<DeleteSecretResponse>(
      `/api/settings/secrets/${encodeURIComponent(name)}`
    );
    return response.data;
  }

  async getConversationSchema(): Promise<AgentServerConversationSettingsSchema> {
    const response = await this.client.get<AgentServerConversationSettingsSchema>(
      '/api/settings/conversation-schema'
    );
    return response.data;
  }

  async listProfiles(): Promise<LLMProfileListResponse> {
    const response = await this.client.get<LLMProfileListResponse>('/api/profiles');
    return response.data;
  }

  async getProfile(
    name: string,
    options: { exposeSecrets?: ExposeSecretsMode } = {}
  ): Promise<LLMProfileDetailResponse> {
    const response = await this.client.get<LLMProfileDetailResponse>(
      `/api/profiles/${encodeURIComponent(name)}`,
      {
        headers: options.exposeSecrets ? { 'X-Expose-Secrets': options.exposeSecrets } : undefined,
      }
    );
    return response.data;
  }

  async saveProfile(
    name: string,
    request: SaveLLMProfileRequest
  ): Promise<LLMProfileMutationResponse> {
    const response = await this.client.post<LLMProfileMutationResponse>(
      `/api/profiles/${encodeURIComponent(name)}`,
      request
    );
    return response.data;
  }

  async deleteProfile(name: string): Promise<LLMProfileMutationResponse> {
    const response = await this.client.delete<LLMProfileMutationResponse>(
      `/api/profiles/${encodeURIComponent(name)}`
    );
    return response.data;
  }

  async renameProfile(name: string, newName: string): Promise<LLMProfileMutationResponse> {
    const response = await this.client.post<LLMProfileMutationResponse>(
      `/api/profiles/${encodeURIComponent(name)}/rename`,
      { new_name: newName }
    );
    return response.data;
  }

  close(): void {
    this.client.close();
  }
}
