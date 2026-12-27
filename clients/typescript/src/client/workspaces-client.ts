import {
  AgentServerFeatureRequirements,
  assertAgentServerSupports,
} from './agent-server-compatibility';
import { HttpClient, type FetchLike, type CallOptions } from './http-client';
import type { ApiKeyProvider, AuthScheme } from './credentials';

export interface WorkspacesClientOptions {
  host: string;
  apiKey?: string;
  apiKeyProvider?: ApiKeyProvider;
  authScheme?: AuthScheme;
  /** Sends every HTTP request. Defaults to the global `fetch`. */
  fetch?: FetchLike;
  timeout?: number;
}

export interface WorkspaceItem {
  id: string;
  name: string;
  path: string;
  parentPath?: string | null;
}

export interface WorkspaceParentItem {
  id: string;
  name: string;
  path: string;
}

export interface WorkspacesListResponse {
  workspaces: WorkspaceItem[];
  workspaceParents: WorkspaceParentItem[];
}

export interface DeleteWorkspaceResponse {
  deleted: boolean;
}

export class WorkspacesClient {
  public readonly host: string;
  public readonly apiKey?: string;
  private readonly client: HttpClient;

  constructor(options: WorkspacesClientOptions) {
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

  async listWorkspaces(callOptions?: CallOptions): Promise<WorkspacesListResponse> {
    await this.ensureWorkspacesSupported();
    const response = await this.client.get<WorkspacesListResponse>('/api/workspaces', callOptions);
    return response.data;
  }

  async addWorkspaces(
    workspaces: WorkspaceItem[],
    callOptions?: CallOptions
  ): Promise<WorkspacesListResponse> {
    await this.ensureWorkspacesSupported();
    const response = await this.client.post<WorkspacesListResponse>(
      '/api/workspaces',
      {
        workspaces,
      },
      callOptions
    );
    return response.data;
  }

  async deleteWorkspace(path: string, callOptions?: CallOptions): Promise<DeleteWorkspaceResponse> {
    await this.ensureWorkspacesSupported();
    const response = await this.client.delete<DeleteWorkspaceResponse>('/api/workspaces', {
      params: { path },
      ...callOptions,
    });
    return response.data;
  }

  async addWorkspaceParents(
    parents: WorkspaceParentItem[],
    callOptions?: CallOptions
  ): Promise<WorkspacesListResponse> {
    await this.ensureWorkspacesSupported();
    const response = await this.client.post<WorkspacesListResponse>(
      '/api/workspaces/parents',
      {
        parents,
      },
      callOptions
    );
    return response.data;
  }

  async deleteWorkspaceParent(
    path: string,
    callOptions?: CallOptions
  ): Promise<DeleteWorkspaceResponse> {
    await this.ensureWorkspacesSupported();
    const response = await this.client.delete<DeleteWorkspaceResponse>('/api/workspaces/parents', {
      params: { path },
      ...callOptions,
    });
    return response.data;
  }

  close(): void {
    this.client.close();
  }

  private async ensureWorkspacesSupported(): Promise<void> {
    await assertAgentServerSupports(this.client, AgentServerFeatureRequirements.workspaces);
  }
}
