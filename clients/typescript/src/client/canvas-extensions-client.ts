import { HttpClient, type FetchLike, type CallOptions } from './http-client';
import type { ApiKeyProvider, AuthScheme } from './credentials';
import { trimTrailingSlashes } from './url-utils';
import type {
  AgentServerAppBackendSessionResponse,
  AgentServerCanvasBackendDataDeleteResponse,
  AgentServerCanvasBackendLogsResponse,
  AgentServerCanvasBackendPrepareResponse,
  AgentServerCanvasBackendStartResponse,
  AgentServerCanvasBackendStatusResponse,
  AgentServerCanvasBackendStopResponse,
} from '../models/agent-server-api';

export interface CanvasExtensionsClientOptions {
  host: string;
  apiKey?: string;
  apiKeyProvider?: ApiKeyProvider;
  authScheme?: AuthScheme;
  /** Sends every HTTP request. Defaults to the global `fetch`. */
  fetch?: FetchLike;
  timeout?: number;
  appBackendIngressUrl?: string;
}

export class CanvasExtensionsClient {
  public readonly host: string;
  public readonly apiKey?: string;
  public readonly appBackendIngressUrl?: string;
  private readonly client: HttpClient;
  private readonly appBackendClient?: HttpClient;

  constructor(options: CanvasExtensionsClientOptions) {
    this.host = trimTrailingSlashes(options.host);
    this.apiKey = options.apiKey;
    this.appBackendIngressUrl =
      options.appBackendIngressUrl === undefined
        ? undefined
        : trimTrailingSlashes(options.appBackendIngressUrl);
    const timeout = options.timeout || 60000;
    this.client = new HttpClient({
      baseUrl: this.host,
      apiKey: this.apiKey,
      apiKeyProvider: options.apiKeyProvider,
      authScheme: options.authScheme,
      fetch: options.fetch,
      timeout,
    });
    if (this.appBackendIngressUrl) {
      this.appBackendClient = new HttpClient({
        baseUrl: this.appBackendIngressUrl,
        apiKey: this.apiKey,
        apiKeyProvider: options.apiKeyProvider,
        authScheme: options.authScheme,
        fetch: options.fetch,
        timeout,
      });
    }
  }

  private backendPath(name: string, suffix = ''): string {
    return `/api/canvas-extensions/installed/${encodeURIComponent(name)}/backend${suffix}`;
  }

  async setEnabled(
    name: string,
    enabled: boolean,
    consent?: { revision: string; secret_refs?: string[] },
    callOptions?: CallOptions
  ): Promise<{ name: string; enabled: boolean }> {
    const response = await this.client.patch<{ name: string; enabled: boolean }>(
      `/api/canvas-extensions/installed/${encodeURIComponent(name)}`,
      { enabled, ...consent },
      callOptions
    );
    return response.data;
  }

  async getBackendStatus(
    name: string,
    callOptions?: CallOptions
  ): Promise<AgentServerCanvasBackendStatusResponse> {
    const response = await this.client.get<AgentServerCanvasBackendStatusResponse>(
      this.backendPath(name),
      callOptions
    );
    return response.data;
  }

  async prepareBackend(
    name: string,
    revision: string,
    callOptions?: CallOptions
  ): Promise<AgentServerCanvasBackendPrepareResponse> {
    const response = await this.client.post<AgentServerCanvasBackendPrepareResponse>(
      this.backendPath(name, '/prepare'),
      { revision },
      callOptions
    );
    return response.data;
  }

  async startBackend(
    name: string,
    revision: string,
    callOptions?: CallOptions
  ): Promise<AgentServerCanvasBackendStartResponse> {
    const response = await this.client.post<AgentServerCanvasBackendStartResponse>(
      this.backendPath(name, '/start'),
      { revision },
      callOptions
    );
    return response.data;
  }

  async grantBackendSecrets(
    name: string,
    revision: string,
    secretRefs: string[],
    callOptions?: CallOptions
  ): Promise<AgentServerCanvasBackendStatusResponse> {
    const response = await this.client.post<AgentServerCanvasBackendStatusResponse>(
      this.backendPath(name, '/secret-grant'),
      { revision, secret_refs: secretRefs },
      callOptions
    );
    return response.data;
  }

  async revokeBackendSecrets(
    name: string,
    callOptions?: CallOptions
  ): Promise<AgentServerCanvasBackendStatusResponse> {
    const response = await this.client.delete<AgentServerCanvasBackendStatusResponse>(
      this.backendPath(name, '/secret-grant'),
      callOptions
    );
    return response.data;
  }

  async stopBackend(
    name: string,
    callOptions?: CallOptions
  ): Promise<AgentServerCanvasBackendStopResponse> {
    const response = await this.client.post<AgentServerCanvasBackendStopResponse>(
      this.backendPath(name, '/stop'),
      undefined,
      callOptions
    );
    return response.data;
  }

  async getBackendLogs(
    name: string,
    limitBytes = 64 * 1024,
    callOptions?: CallOptions
  ): Promise<AgentServerCanvasBackendLogsResponse> {
    const response = await this.client.get<AgentServerCanvasBackendLogsResponse>(
      this.backendPath(name, '/logs'),
      { params: { limit_bytes: limitBytes }, ...callOptions }
    );
    return response.data;
  }

  async deleteBackendData(
    name: string,
    callOptions?: CallOptions
  ): Promise<AgentServerCanvasBackendDataDeleteResponse> {
    const response = await this.client.delete<AgentServerCanvasBackendDataDeleteResponse>(
      this.backendPath(name, '/data'),
      callOptions
    );
    return response.data;
  }

  /**
   * Bootstrap an authenticated session for an app backend.
   *
   * `signal` is the caller's lifecycle signal (e.g. a React mount
   * `AbortController`); it is combined with the client timeout so teardown or a
   * retry cancels the in-flight bootstrap instead of letting it resolve into a
   * superseded consumer and revoke the session the live frame is using.
   */
  async createAppBackendSession(
    name: string,
    signal?: AbortSignal,
    callOptions?: CallOptions
  ): Promise<AgentServerAppBackendSessionResponse> {
    const client = this.requireAppBackendClient();
    const response = await client.post<AgentServerAppBackendSessionResponse>(
      `/app-backends/${encodeURIComponent(name)}/session`,
      undefined,
      { credentials: 'include', signal, ...callOptions }
    );
    return response.data;
  }

  async revokeAppBackendSession(
    name: string,
    signal?: AbortSignal,
    callOptions?: CallOptions
  ): Promise<void> {
    const client = this.requireAppBackendClient();
    await client.delete(`/app-backends/${encodeURIComponent(name)}/session`, {
      credentials: 'include',
      acceptableStatusCodes: new Set([204]),
      signal,
      ...callOptions,
    });
  }

  private requireAppBackendClient(): HttpClient {
    if (!this.appBackendClient) {
      throw new Error(
        'Canvas App backend ingress is unavailable; use app_backend_ingress_url from /server_info'
      );
    }
    return this.appBackendClient;
  }

  close(): void {
    this.client.close();
    this.appBackendClient?.close();
  }
}
