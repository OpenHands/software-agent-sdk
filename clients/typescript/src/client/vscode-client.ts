import { createRuntimeHttpClients } from './runtime-transport';
import type { RuntimeServiceClientOptions } from './runtime-transport';
import type { HttpClient, CallOptions } from './http-client';
import { VSCodeStatusResponse, VSCodeUrlResponse } from '../models/api';

export type VSCodeClientOptions = RuntimeServiceClientOptions;

export interface GetVSCodeUrlOptions {
  baseUrl?: string;
  workspaceDir?: string;
}

export class VSCodeClient {
  public readonly host: string;
  public readonly apiKey?: string;
  private readonly client: HttpClient;

  constructor(options: VSCodeClientOptions) {
    const { runtimeClient } = createRuntimeHttpClients(options);
    this.host = options.host.replace(/\/$/, '');
    this.apiKey = options.apiKey;
    this.client = runtimeClient;
  }

  async getUrl(
    options: GetVSCodeUrlOptions = {},
    callOptions?: CallOptions
  ): Promise<string | null> {
    const response = await this.client.get<VSCodeUrlResponse>('/api/vscode/url', {
      params: {
        ...(options.baseUrl ? { base_url: options.baseUrl } : {}),
        ...(options.workspaceDir ? { workspace_dir: options.workspaceDir } : {}),
      },
      ...callOptions,
    });
    return response.data.url;
  }

  async getStatus(callOptions?: CallOptions): Promise<VSCodeStatusResponse> {
    const response = await this.client.get<VSCodeStatusResponse>('/api/vscode/status', callOptions);
    return response.data;
  }

  close(): void {
    this.client.close();
  }
}
