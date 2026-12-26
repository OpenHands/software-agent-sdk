import { HttpClient, type FetchLike, type CallOptions } from './http-client';
import type { ApiKeyProvider, AuthScheme } from './credentials';
import type { SubAgentsRequest, SubAgentsResponse } from '../models/api';

export interface SubAgentsClientOptions {
  host: string;
  apiKey?: string;
  apiKeyProvider?: ApiKeyProvider;
  authScheme?: AuthScheme;
  /** Sends every HTTP request. Defaults to the global `fetch`. */
  fetch?: FetchLike;
  timeout?: number;
}

/**
 * Client for the agent-server's sub-agents catalog.
 *
 * A single read endpoint (`POST /api/sub-agents`) listing the file-based and
 * built-in sub-agents available to a workspace. Read-only: it discovers the
 * catalog, it does not mutate it.
 */
export class SubAgentsClient {
  public readonly host: string;
  public readonly apiKey?: string;
  private readonly client: HttpClient;

  constructor(options: SubAgentsClientOptions) {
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

  /**
   * List the file-based and built-in sub-agents for the workspace.
   *
   * Merged first-wins by name with precedence project > user > builtin.
   */
  async getSubAgents(
    request: SubAgentsRequest = {},
    callOptions?: CallOptions
  ): Promise<SubAgentsResponse> {
    const response = await this.client.post<SubAgentsResponse>(
      '/api/sub-agents',
      request,
      callOptions
    );
    return response.data;
  }

  close(): void {
    this.client.close();
  }
}
