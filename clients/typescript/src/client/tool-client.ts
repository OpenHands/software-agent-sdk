import { HttpClient, type FetchLike, type CallOptions } from './http-client';
import type { ApiKeyProvider, AuthScheme } from './credentials';
import type { ToolCatalogResponse } from '../models/tool-catalog';

export interface ToolClientOptions {
  host: string;
  apiKey?: string;
  apiKeyProvider?: ApiKeyProvider;
  authScheme?: AuthScheme;
  /** Sends every HTTP request. Defaults to the global `fetch`. */
  fetch?: FetchLike;
  timeout?: number;
}

export class ToolClient {
  public readonly host: string;
  public readonly apiKey?: string;
  private readonly client: HttpClient;

  constructor(options: ToolClientOptions) {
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

  async listTools(callOptions?: CallOptions): Promise<string[]> {
    const response = await this.client.get<string[]>('/api/tools/', callOptions);
    return response.data;
  }

  /** Tools a client may offer when configuring an agent. */
  async getToolCatalog(callOptions?: CallOptions): Promise<ToolCatalogResponse> {
    const response = await this.client.get<ToolCatalogResponse>('/api/tools/catalog', callOptions);
    return response.data;
  }

  close(): void {
    this.client.close();
  }
}
