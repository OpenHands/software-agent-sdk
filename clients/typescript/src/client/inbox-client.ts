import { HttpClient } from './http-client';
import type { ApiKeyProvider, AuthScheme } from './credentials';

/**
 * The inbox (`/api/inbox`): every conversation, grouped by what it needs from
 * the user, from the server's conversation catalog.
 *
 * The inbox is an experimental feature (`inbox` under
 * `/api/settings/experimental`). While it is on, the server reads each
 * finished turn to tell whether it asks the user something or is done. While
 * it is off, and on servers without it, every route answers 404.
 */

export interface InboxClientOptions {
  host: string;
  apiKey?: string;
  apiKeyProvider?: ApiKeyProvider;
  authScheme?: AuthScheme;
  timeout?: number;
}

/** What a conversation needs from the user, most urgent first. */
export const CONVERSATION_ATTENTION_ORDER = [
  'needs_you',
  'asking',
  'working',
  'idle',
  'resolved',
] as const;

export type ConversationAttention = (typeof CONVERSATION_ATTENTION_ORDER)[number];

/** The inbox's groups, most urgent first. `asking` is in `needs_you`. */
export const INBOX_GROUPS = ['needs_you', 'working', 'idle', 'resolved'] as const;

export type InboxGroup = (typeof INBOX_GROUPS)[number];

export type InboxCounts = Record<InboxGroup, number>;

export interface InboxConversation {
  conversation_id: string;
  title: string | null;
  execution_status: string;
  attention: ConversationAttention;
  /** The question, in one line, while `attention` is `asking`. */
  ask: string | null;
  /** Who resolved it: the user, or the server (its agent or the judge). */
  resolved: 'user' | 'auto' | null;
  /** Why the server resolved it, such as `0.93 nothing`. */
  resolve_note: string | null;
  /** The `project` tag, when it has one. */
  project_id: string | null;
  parent_conversation_id: string | null;
  tags: Record<string, string>;
  created_at: string;
  updated_at: string;
}

export interface InboxPage {
  /** How many conversations each group holds, over all pages. */
  counts: InboxCounts;
  /** The group `items` come from, when one was asked. */
  group: InboxGroup | null;
  /** Newest-updated first. */
  items: InboxConversation[];
  next_page_id: string | null;
}

export interface InboxQuery {
  /** The group to list; leave out for the counts alone. */
  group?: InboxGroup;
  pageId?: string;
  /** 1 to 100; the server's default is 20. */
  limit?: number;
}

const EMPTY_COUNTS: InboxCounts = { needs_you: 0, working: 0, idle: 0, resolved: 0 };

const conversationPath = (conversationId: string, suffix: string): string =>
  `/api/inbox/${encodeURIComponent(conversationId)}${suffix}`;

export class InboxClient {
  public readonly host: string;
  public readonly apiKey?: string;
  private readonly client: HttpClient;

  constructor(options: InboxClientOptions) {
    this.host = options.host.replace(/\/$/, '');
    this.apiKey = options.apiKey;
    this.client = new HttpClient({
      baseUrl: this.host,
      apiKey: this.apiKey,
      apiKeyProvider: options.apiKeyProvider,
      authScheme: options.authScheme,
      timeout: options.timeout || 60000,
    });
  }

  /** Every group's count, and one page of `query.group` when given. */
  async getInbox(query: InboxQuery = {}): Promise<InboxPage> {
    const params: Record<string, string | number> = {};
    if (query.group !== undefined) params.group = query.group;
    if (query.pageId !== undefined) params.page_id = query.pageId;
    if (query.limit !== undefined) params.limit = query.limit;
    const response = await this.client.get<InboxPage>(
      '/api/inbox',
      Object.keys(params).length ? { params } : undefined
    );
    return {
      counts: { ...EMPTY_COUNTS, ...response.data.counts },
      group: response.data.group ?? null,
      items: response.data.items ?? [],
      next_page_id: response.data.next_page_id ?? null,
    };
  }

  /**
   * Resolve a conversation for the user (`resolved=user`). Idempotent. Use
   * this rather than a tag PATCH: with the inbox on, the server owns the
   * attention tags.
   */
  async resolveConversation(conversationId: string): Promise<void> {
    await this.client.post(conversationPath(conversationId, '/resolve'));
  }

  /** Reopen a resolved conversation. Idempotent. */
  async reopenConversation(conversationId: string): Promise<void> {
    await this.client.post(conversationPath(conversationId, '/reopen'));
  }
}
