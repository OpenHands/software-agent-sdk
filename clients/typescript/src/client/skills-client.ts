import { HttpClient, type FetchLike, type CallOptions } from './http-client';
import type { ApiKeyProvider, AuthScheme } from './credentials';
import type {
  InstallSkillRequest,
  InstalledSkillInfo,
  InstalledSkillsResponse,
  MarketplaceResponse,
  RefreshSkillResponse,
  SkillActionResponse,
  SkillsRequest,
  SkillsResponse,
  SyncResponse,
  ToggleSkillResponse,
} from '../models/api';

export interface SkillsClientOptions {
  host: string;
  apiKey?: string;
  apiKeyProvider?: ApiKeyProvider;
  authScheme?: AuthScheme;
  /** Sends every HTTP request. Defaults to the global `fetch`. */
  fetch?: FetchLike;
  timeout?: number;
}

export class SkillsClient {
  public readonly host: string;
  public readonly apiKey?: string;
  private readonly client: HttpClient;

  constructor(options: SkillsClientOptions) {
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

  async getSkills(request: SkillsRequest = {}, callOptions?: CallOptions): Promise<SkillsResponse> {
    const response = await this.client.post<SkillsResponse>('/api/skills', request, callOptions);
    return response.data;
  }

  async syncSkills(callOptions?: CallOptions): Promise<SyncResponse> {
    const response = await this.client.post<SyncResponse>('/api/skills/sync', {}, callOptions);
    return response.data;
  }

  async installSkill(
    request: InstallSkillRequest,
    callOptions?: CallOptions
  ): Promise<InstalledSkillInfo> {
    const response = await this.client.post<InstalledSkillInfo>(
      '/api/skills/install',
      request,
      callOptions
    );
    return response.data;
  }

  async listInstalledSkills(callOptions?: CallOptions): Promise<InstalledSkillsResponse> {
    const response = await this.client.get<InstalledSkillsResponse>(
      '/api/skills/installed',
      callOptions
    );
    return response.data;
  }

  async getInstalledSkill(
    skillName: string,
    callOptions?: CallOptions
  ): Promise<InstalledSkillInfo> {
    const response = await this.client.get<InstalledSkillInfo>(
      `/api/skills/installed/${encodeURIComponent(skillName)}`,
      callOptions
    );
    return response.data;
  }

  async toggleSkill(
    skillName: string,
    enabled: boolean,
    callOptions?: CallOptions
  ): Promise<ToggleSkillResponse> {
    const response = await this.client.patch<ToggleSkillResponse>(
      `/api/skills/installed/${encodeURIComponent(skillName)}`,
      { enabled },
      callOptions
    );
    return response.data;
  }

  async uninstallSkill(skillName: string, callOptions?: CallOptions): Promise<SkillActionResponse> {
    const response = await this.client.delete<SkillActionResponse>(
      `/api/skills/installed/${encodeURIComponent(skillName)}`,
      callOptions
    );
    return response.data;
  }

  async refreshSkill(skillName: string, callOptions?: CallOptions): Promise<RefreshSkillResponse> {
    const response = await this.client.post<RefreshSkillResponse>(
      `/api/skills/installed/${encodeURIComponent(skillName)}/refresh`,
      undefined,
      callOptions
    );
    return response.data;
  }

  async getMarketplace(callOptions?: CallOptions): Promise<MarketplaceResponse> {
    const response = await this.client.get<MarketplaceResponse>(
      '/api/skills/marketplace',
      callOptions
    );
    return response.data;
  }

  close(): void {
    this.client.close();
  }
}
