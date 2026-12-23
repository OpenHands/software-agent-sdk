import { HttpClient, type FetchLike, type CallOptions } from './http-client';
import type { ApiKeyProvider, AuthScheme } from './credentials';
import {
  ActivateMetaProfileResponse,
  MetaProfile,
  MetaProfileDetailResponse,
  MetaProfileListResponse,
  MetaProfileMutationResponse,
} from '../models/api';

export interface MetaProfilesClientOptions {
  host: string;
  apiKey?: string;
  apiKeyProvider?: ApiKeyProvider;
  authScheme?: AuthScheme;
  /** Sends every HTTP request. Defaults to the global `fetch`. */
  fetch?: FetchLike;
  timeout?: number;
}

/**
 * Client for the agent-server ``/api/meta-profiles`` endpoints.
 *
 * A meta-profile is a model-routing configuration consumed by the
 * ``route_task_to_model`` tool. Unlike LLM profiles, meta-profiles hold no
 * secrets — they are plain JSON documents — so there is no secret-exposure
 * handling here.
 */
export class MetaProfilesClient {
  public readonly host: string;
  public readonly apiKey?: string;
  private readonly client: HttpClient;

  constructor(options: MetaProfilesClientOptions) {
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

  async listMetaProfiles(callOptions?: CallOptions): Promise<MetaProfileListResponse> {
    const response = await this.client.get<MetaProfileListResponse>(
      '/api/meta-profiles',
      callOptions
    );
    return response.data;
  }

  async getMetaProfile(
    name: string,
    callOptions?: CallOptions
  ): Promise<MetaProfileDetailResponse> {
    const response = await this.client.get<MetaProfileDetailResponse>(
      `/api/meta-profiles/${encodeURIComponent(name)}`,
      callOptions
    );
    return response.data;
  }

  async saveMetaProfile(
    name: string,
    config: MetaProfile,
    callOptions?: CallOptions
  ): Promise<MetaProfileMutationResponse> {
    const response = await this.client.post<MetaProfileMutationResponse>(
      `/api/meta-profiles/${encodeURIComponent(name)}`,
      config,
      callOptions
    );
    return response.data;
  }

  async deleteMetaProfile(
    name: string,
    callOptions?: CallOptions
  ): Promise<MetaProfileMutationResponse> {
    const response = await this.client.delete<MetaProfileMutationResponse>(
      `/api/meta-profiles/${encodeURIComponent(name)}`,
      callOptions
    );
    return response.data;
  }

  async activateMetaProfile(
    name: string,
    callOptions?: CallOptions
  ): Promise<ActivateMetaProfileResponse> {
    const response = await this.client.post<ActivateMetaProfileResponse>(
      `/api/meta-profiles/${encodeURIComponent(name)}/activate`,
      {},
      callOptions
    );
    return response.data;
  }

  close(): void {
    this.client.close();
  }
}
