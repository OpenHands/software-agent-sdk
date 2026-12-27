import { HttpClient, type FetchLike, type CallOptions } from './http-client';
import type { ApiKeyProvider, AuthScheme } from './credentials';
import {
  ActivateProfileResponse,
  ExposeSecretsMode,
  ProfileDetailResponse,
  ProfileListResponse,
  ProfileMutationResponse,
  SaveProfileRequest,
  ValidateProfileResponse,
} from '../models/api';

export interface ProfilesClientOptions {
  host: string;
  apiKey?: string;
  apiKeyProvider?: ApiKeyProvider;
  authScheme?: AuthScheme;
  /** Sends every HTTP request. Defaults to the global `fetch`. */
  fetch?: FetchLike;
  timeout?: number;
}

export interface GetProfileOptions {
  /**
   * Controls server-side secret exposure via the ``X-Expose-Secrets`` header:
   * - ``encrypted``: cipher-encrypted values (safe for frontend round-trip)
   * - ``plaintext``: raw secret values (backend clients only)
   * - omitted: ``api_key`` is nulled, with ``api_key_set`` indicator
   */
  exposeSecrets?: ExposeSecretsMode;
}

export class ProfilesClient {
  public readonly host: string;
  public readonly apiKey?: string;
  private readonly client: HttpClient;

  constructor(options: ProfilesClientOptions) {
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

  async listProfiles(callOptions?: CallOptions): Promise<ProfileListResponse> {
    const response = await this.client.get<ProfileListResponse>('/api/profiles', callOptions);
    return response.data;
  }

  async getProfile(
    name: string,
    options: GetProfileOptions = {},
    callOptions?: CallOptions
  ): Promise<ProfileDetailResponse> {
    const headers: Record<string, string> = {};
    if (options.exposeSecrets) {
      headers['X-Expose-Secrets'] = options.exposeSecrets;
    }
    const response = await this.client.get<ProfileDetailResponse>(
      `/api/profiles/${encodeURIComponent(name)}`,
      { headers, ...callOptions }
    );
    return response.data;
  }

  async saveProfile(
    name: string,
    request: SaveProfileRequest,
    callOptions?: CallOptions
  ): Promise<ProfileMutationResponse> {
    const response = await this.client.post<ProfileMutationResponse>(
      `/api/profiles/${encodeURIComponent(name)}`,
      request,
      callOptions
    );
    return response.data;
  }

  async deleteProfile(name: string, callOptions?: CallOptions): Promise<ProfileMutationResponse> {
    const response = await this.client.delete<ProfileMutationResponse>(
      `/api/profiles/${encodeURIComponent(name)}`,
      callOptions
    );
    return response.data;
  }

  async renameProfile(
    name: string,
    newName: string,
    callOptions?: CallOptions
  ): Promise<ProfileMutationResponse> {
    const response = await this.client.post<ProfileMutationResponse>(
      `/api/profiles/${encodeURIComponent(name)}/rename`,
      { new_name: newName },
      callOptions
    );
    return response.data;
  }

  async activateProfile(name: string, callOptions?: CallOptions): Promise<ActivateProfileResponse> {
    const response = await this.client.post<ActivateProfileResponse>(
      `/api/profiles/${encodeURIComponent(name)}/activate`,
      {},
      callOptions
    );
    return response.data;
  }

  /**
   * Pre-flight check: fire a minimal LLM completion (``ping``,
   * ``max_tokens=1``) with the submitted config to catch misconfigurations
   * (invalid model names, missing provider prefixes, bad base URLs, invalid
   * API keys) before a profile is saved.
   *
   * A structured ``{ valid: false, error: { type, message } }`` response is
   * returned on blocking errors. Transient errors (rate limits, timeouts) are
   * non-blocking (``valid: true``). Older agent-server versions that do not
   * implement the endpoint respond 404, which surfaces as an ``HttpError`` so
   * callers can treat it as "no verdict" and proceed.
   */
  async validateProfile(
    name: string,
    request: SaveProfileRequest,
    callOptions?: CallOptions
  ): Promise<ValidateProfileResponse> {
    const response = await this.client.post<ValidateProfileResponse>(
      `/api/profiles/${encodeURIComponent(name)}/validate`,
      request,
      callOptions
    );
    return response.data;
  }

  close(): void {
    this.client.close();
  }
}
