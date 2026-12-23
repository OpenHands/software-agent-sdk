import { HttpClient, type FetchLike, type CallOptions } from './http-client';
import type { ApiKeyProvider, AuthScheme } from './credentials';
import {
  LLMSubscriptionDevicePollRequest,
  LLMSubscriptionDeviceStartResponse,
  LLMSubscriptionModelsResponse,
  LLMSubscriptionStatusResponse,
  ModelsResponse,
  ProvidersResponse,
  VerifiedModelsResponse,
} from '../models/api';

export interface LLMMetadataClientOptions {
  host: string;
  apiKey?: string;
  apiKeyProvider?: ApiKeyProvider;
  authScheme?: AuthScheme;
  /** Sends every HTTP request. Defaults to the global `fetch`. */
  fetch?: FetchLike;
  timeout?: number;
}

export class LLMMetadataClient {
  public readonly host: string;
  public readonly apiKey?: string;
  private readonly client: HttpClient;

  constructor(options: LLMMetadataClientOptions) {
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

  async getProviders(callOptions?: CallOptions): Promise<string[]> {
    const response = await this.client.get<ProvidersResponse>('/api/llm/providers', callOptions);
    return response.data.providers;
  }

  async getModels(provider?: string, callOptions?: CallOptions): Promise<string[]> {
    const response = await this.client.get<ModelsResponse>('/api/llm/models', {
      params: provider ? { provider } : undefined,
      ...callOptions,
    });
    return response.data.models;
  }

  async getVerifiedModels(callOptions?: CallOptions): Promise<Record<string, string[]>> {
    const response = await this.client.get<VerifiedModelsResponse>(
      '/api/llm/models/verified',
      callOptions
    );
    return response.data.models;
  }

  async getOpenAISubscriptionModels(callOptions?: CallOptions): Promise<string[]> {
    const response = await this.client.get<LLMSubscriptionModelsResponse>(
      '/api/llm/subscription/openai/models',
      callOptions
    );
    return response.data.models;
  }

  async getOpenAISubscriptionStatus(
    callOptions?: CallOptions
  ): Promise<LLMSubscriptionStatusResponse> {
    const response = await this.client.get<LLMSubscriptionStatusResponse>(
      '/api/llm/subscription/openai/status',
      callOptions
    );
    return response.data;
  }

  async startOpenAISubscriptionDeviceLogin(
    callOptions?: CallOptions
  ): Promise<LLMSubscriptionDeviceStartResponse> {
    const response = await this.client.post<LLMSubscriptionDeviceStartResponse>(
      '/api/llm/subscription/openai/device/start',
      undefined,
      callOptions
    );
    return response.data;
  }

  async pollOpenAISubscriptionDeviceLogin(
    deviceCode: string,
    callOptions?: CallOptions
  ): Promise<LLMSubscriptionStatusResponse> {
    const body: LLMSubscriptionDevicePollRequest = { device_code: deviceCode };
    const response = await this.client.post<LLMSubscriptionStatusResponse>(
      '/api/llm/subscription/openai/device/poll',
      body,
      callOptions
    );
    return response.data;
  }

  async logoutOpenAISubscription(
    callOptions?: CallOptions
  ): Promise<LLMSubscriptionStatusResponse> {
    const response = await this.client.post<LLMSubscriptionStatusResponse>(
      '/api/llm/subscription/openai/logout',
      undefined,
      callOptions
    );
    return response.data;
  }

  close(): void {
    this.client.close();
  }
}
