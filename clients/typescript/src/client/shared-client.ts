import { HttpClient, type FetchLike, type CallOptions } from './http-client';
import type { ApiKeyProvider, AuthScheme } from './credentials';
import type { EventPage, SharedConversation } from '../models/api';

export interface SharedClientOptions {
  host: string;
  apiKey?: string;
  apiKeyProvider?: ApiKeyProvider;
  authScheme?: AuthScheme;
  /** Sends every HTTP request. Defaults to the global `fetch`. */
  fetch?: FetchLike;
  timeout?: number;
}

export interface SharedEventSearchOptions {
  conversationId: string;
  limit?: number;
  pageId?: string;
}

export class SharedClient {
  public readonly host: string;
  public readonly apiKey?: string;
  private readonly client: HttpClient;

  constructor(options: SharedClientOptions) {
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

  async getSharedConversations(
    ids: string[],
    callOptions?: CallOptions
  ): Promise<Array<SharedConversation | null>> {
    const response = await this.client.get<Array<SharedConversation | null>>(
      '/api/shared-conversations',
      { params: { ids }, ...callOptions }
    );
    return response.data;
  }

  async getSharedConversation(
    id: string,
    callOptions?: CallOptions
  ): Promise<SharedConversation | null> {
    const conversations = await this.getSharedConversations([id], callOptions);
    return conversations[0] ?? null;
  }

  async searchSharedEvents(
    options: SharedEventSearchOptions,
    callOptions?: CallOptions
  ): Promise<EventPage> {
    const response = await this.client.get<EventPage>('/api/shared-events/search', {
      params: {
        conversation_id: options.conversationId,
        limit: options.limit,
        page_id: options.pageId,
      },
      ...callOptions,
    });
    return response.data;
  }

  close(): void {
    this.client.close();
  }
}
