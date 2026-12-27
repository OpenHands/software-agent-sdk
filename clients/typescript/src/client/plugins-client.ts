import { HttpClient, type FetchLike, type CallOptions } from './http-client';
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
  /** Sends every HTTP request. Defaults to the global `fetch`. */
  fetch?: FetchLike;
  timeout?: number;
}

export class PluginsClient {
  public readonly host: string;
  public readonly apiKey?: string;
  private readonly apiKeyProvider?: ApiKeyProvider;
  private readonly authScheme?: AuthScheme;
  private readonly fetch?: FetchLike;
  private readonly client: HttpClient;

  constructor(options: PluginsClientOptions) {
    this.host = options.host.replace(/\/$/, '');
    this.apiKey = options.apiKey;
    this.apiKeyProvider = options.apiKeyProvider;
    this.authScheme = options.authScheme;
    this.fetch = options.fetch;
    this.client = new HttpClient({
      baseUrl: this.host,
      apiKey: this.apiKey,
      apiKeyProvider: options.apiKeyProvider,
      authScheme: options.authScheme,
      fetch: options.fetch,
      timeout: options.timeout || 60000,
    });
  }

  async getPlugins(
    request: PluginsRequest = {},
    callOptions?: CallOptions
  ): Promise<PluginsResponse> {
    const response = await this.client.post<PluginsResponse>('/api/plugins', request, callOptions);
    return response.data;
  }

  async getPluginsMarketplace(callOptions?: CallOptions): Promise<MarketplaceCatalogResponse> {
    const response = await this.client.get<MarketplaceCatalogResponse>(
      '/api/plugins/marketplace',
      callOptions
    );
    return response.data;
  }

  async installPlugin(
    request: InstallPluginRequest,
    callOptions?: CallOptions
  ): Promise<InstalledPluginInfo> {
    const response = await this.client.post<InstalledPluginInfo>(
      '/api/plugins/install',
      request,
      callOptions
    );
    return response.data;
  }

  async listInstalledPlugins(callOptions?: CallOptions): Promise<InstalledPluginsResponse> {
    const response = await this.client.get<InstalledPluginsResponse>(
      '/api/plugins/installed',
      callOptions
    );
    return response.data;
  }

  async getInstalledPlugin(
    pluginName: string,
    callOptions?: CallOptions
  ): Promise<InstalledPluginInfo> {
    const response = await this.client.get<InstalledPluginInfo>(
      `/api/plugins/installed/${encodeURIComponent(pluginName)}`,
      callOptions
    );
    return response.data;
  }

  async setPluginEnabled(
    pluginName: string,
    enabled: boolean,
    callOptions?: CallOptions
  ): Promise<TogglePluginResponse> {
    const response = await this.client.patch<TogglePluginResponse>(
      `/api/plugins/installed/${encodeURIComponent(pluginName)}`,
      { enabled },
      callOptions
    );
    return response.data;
  }

  async uninstallPlugin(
    pluginName: string,
    callOptions?: CallOptions
  ): Promise<PluginActionResponse> {
    const response = await this.client.delete<PluginActionResponse>(
      `/api/plugins/installed/${encodeURIComponent(pluginName)}`,
      callOptions
    );
    return response.data;
  }

  /** Load a plugin into one conversation from its registered marketplaces. */
  async loadPluginForConversation(
    conversationId: string,
    pluginRef: string,
    callOptions?: CallOptions
  ): Promise<AgentServerLoadPluginResponse> {
    return new ConversationClient({
      host: this.host,
      apiKey: this.apiKey,
      apiKeyProvider: this.apiKeyProvider,
      authScheme: this.authScheme,
      fetch: this.fetch,
    }).loadPlugin(conversationId, pluginRef, callOptions);
  }

  async refreshPlugin(
    pluginName: string,
    callOptions?: CallOptions
  ): Promise<RefreshPluginResponse> {
    const response = await this.client.post<RefreshPluginResponse>(
      `/api/plugins/installed/${encodeURIComponent(pluginName)}/refresh`,
      undefined,
      callOptions
    );
    return response.data;
  }

  close(): void {
    this.client.close();
  }
}
