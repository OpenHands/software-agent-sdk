import { HttpClient } from './http-client';
import type { ApiKeyProvider, AuthScheme } from './credentials';
import { ConversationClient } from './conversation-client';
import type { AgentServerLoadPluginResponse } from '../models/agent-server-api';
import type {
  InstallPluginRequest,
  InstalledPluginInfo,
  InstalledPluginsResponse,
  MarketplaceCatalogResponse,
  PluginActionResponse,
  PluginsRequest,
  PluginsResponse,
  RefreshPluginResponse,
  TogglePluginResponse,
} from '../models/api';

export interface PluginsClientOptions {
  host: string;
  apiKey?: string;
  apiKeyProvider?: ApiKeyProvider;
  authScheme?: AuthScheme;
  timeout?: number;
}

export class PluginsClient {
  public readonly host: string;
  public readonly apiKey?: string;
  private readonly apiKeyProvider?: ApiKeyProvider;
  private readonly authScheme?: AuthScheme;
  private readonly client: HttpClient;

  constructor(options: PluginsClientOptions) {
    this.host = options.host.replace(/\/$/, '');
    this.apiKey = options.apiKey;
    this.apiKeyProvider = options.apiKeyProvider;
    this.authScheme = options.authScheme;
    this.client = new HttpClient({
      baseUrl: this.host,
      apiKey: this.apiKey,
      apiKeyProvider: options.apiKeyProvider,
      authScheme: options.authScheme,
      timeout: options.timeout || 60000,
    });
  }

  async getPlugins(request: PluginsRequest = {}): Promise<PluginsResponse> {
    const response = await this.client.post<PluginsResponse>('/api/plugins', request);
    return response.data;
  }

  async getPluginsMarketplace(): Promise<MarketplaceCatalogResponse> {
    const response = await this.client.get<MarketplaceCatalogResponse>('/api/plugins/marketplace');
    return response.data;
  }

  async installPlugin(request: InstallPluginRequest): Promise<InstalledPluginInfo> {
    const response = await this.client.post<InstalledPluginInfo>('/api/plugins/install', request);
    return response.data;
  }

  async listInstalledPlugins(): Promise<InstalledPluginsResponse> {
    const response = await this.client.get<InstalledPluginsResponse>('/api/plugins/installed');
    return response.data;
  }

  async getInstalledPlugin(pluginName: string): Promise<InstalledPluginInfo> {
    const response = await this.client.get<InstalledPluginInfo>(
      `/api/plugins/installed/${encodeURIComponent(pluginName)}`
    );
    return response.data;
  }

  async setPluginEnabled(pluginName: string, enabled: boolean): Promise<TogglePluginResponse> {
    const response = await this.client.patch<TogglePluginResponse>(
      `/api/plugins/installed/${encodeURIComponent(pluginName)}`,
      { enabled }
    );
    return response.data;
  }

  async uninstallPlugin(pluginName: string): Promise<PluginActionResponse> {
    const response = await this.client.delete<PluginActionResponse>(
      `/api/plugins/installed/${encodeURIComponent(pluginName)}`
    );
    return response.data;
  }

  /** Load a plugin into one conversation from its registered marketplaces. */
  async loadPluginForConversation(
    conversationId: string,
    pluginRef: string
  ): Promise<AgentServerLoadPluginResponse> {
    return new ConversationClient({
      host: this.host,
      apiKey: this.apiKey,
      apiKeyProvider: this.apiKeyProvider,
      authScheme: this.authScheme,
    }).loadPlugin(conversationId, pluginRef);
  }

  async refreshPlugin(pluginName: string): Promise<RefreshPluginResponse> {
    const response = await this.client.post<RefreshPluginResponse>(
      `/api/plugins/installed/${encodeURIComponent(pluginName)}/refresh`
    );
    return response.data;
  }

  close(): void {
    this.client.close();
  }
}
