import { HttpClient, type FetchLike, type CallOptions } from './http-client';
import type { ApiKeyProvider, AuthScheme } from './credentials';
import { AliveStatus, HealthStatus, ReadyStatus } from '../models/api';
import { ServerInfo } from '../types/base';

export interface ServerClientOptions {
  host: string;
  apiKey?: string;
  apiKeyProvider?: ApiKeyProvider;
  authScheme?: AuthScheme;
  /** Sends every HTTP request. Defaults to the global `fetch`. */
  fetch?: FetchLike;
  timeout?: number;
}

export class ServerClient {
  public readonly host: string;
  public readonly apiKey?: string;
  private readonly client: HttpClient;

  constructor(options: ServerClientOptions) {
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

  async getRoot<T = unknown>(callOptions?: CallOptions): Promise<T> {
    const response = await this.client.get<T>('/', callOptions);
    return response.data;
  }

  async getAlive(callOptions?: CallOptions): Promise<AliveStatus> {
    const response = await this.client.get<AliveStatus>('/alive', callOptions);
    return response.data;
  }

  async getHealth(callOptions?: CallOptions): Promise<HealthStatus> {
    const response = await this.client.get<HealthStatus>('/health', callOptions);
    return response.data;
  }

  async getReady(callOptions?: CallOptions): Promise<ReadyStatus> {
    const response = await this.client.get<ReadyStatus>('/ready', {
      acceptableStatusCodes: new Set([200, 503]),
      ...callOptions,
    });
    return response.data;
  }

  async getServerInfo(callOptions?: CallOptions): Promise<ServerInfo> {
    const response = await this.client.get<ServerInfo>('/server_info', callOptions);
    return response.data;
  }

  close(): void {
    this.client.close();
  }
}
