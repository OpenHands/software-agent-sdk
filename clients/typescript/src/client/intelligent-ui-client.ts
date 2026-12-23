import { HttpClient } from './http-client';

/**
 * The intelligent interface (experimental feature `intelligent_ui`): the helper
 * model the user picks from their saved LLM profiles, its daily limit, and the
 * niceties it makes. Every route answers 404 while the feature is off.
 */

/**
 * `off`: nothing picked · `missing`: the picked profile was deleted ·
 * `paused`: today's limit is spent · `failing`: its last calls failed.
 */
export type HelperStatus = 'off' | 'ready' | 'missing' | 'paused' | 'failing';

export interface HelperInfo {
  profile: string | null;
  model: string | null;
  status: HelperStatus;
  /** Typical cost of one use, in US dollars; null when the price is unknown. */
  cost_per_use: number | null;
}

export interface HelperSpend {
  today_cost: number;
  today_uses: number;
  week_cost: number;
  week_uses: number;
  last_ok_at: string | null;
  last_error: string | null;
  last_error_at: string | null;
}

export interface HelperProfileChoice {
  profile: string;
  model: string;
  cost_per_use: number | null;
}

export interface IntelligentUISettings {
  helper: HelperInfo;
  /** US dollars per day; the niceties pause once it is spent. */
  daily_limit: number;
  spend: HelperSpend;
  /** Every saved LLM profile, cheapest typical use first. */
  choices: HelperProfileChoice[];
}

/** Fields left out keep their value; `helper_profile: null` turns the helper off. */
export interface IntelligentUIUpdate {
  helper_profile?: string | null;
  daily_limit?: number;
}

export interface SuggestedReplies {
  replies: string[];
  for_event_id: string | null;
  profile: string | null;
  model: string | null;
  cost_per_use: number | null;
}

export interface IntelligentUIClientOptions {
  host: string;
  apiKey?: string;
  timeout?: number;
}

export class IntelligentUIClient {
  private readonly client: HttpClient;

  constructor(options: IntelligentUIClientOptions) {
    this.client = new HttpClient({
      baseUrl: options.host.replace(/\/$/, ''),
      apiKey: options.apiKey,
      timeout: options.timeout || 60000,
    });
  }

  async getSettings(): Promise<IntelligentUISettings> {
    return (await this.client.get<IntelligentUISettings>('/api/settings/intelligent-ui')).data;
  }

  async updateSettings(update: IntelligentUIUpdate): Promise<IntelligentUISettings> {
    return (await this.client.patch<IntelligentUISettings>('/api/settings/intelligent-ui', update))
      .data;
  }

  /** One tiny call on the helper, even while it is failing. */
  async testHelper(): Promise<{ ok: boolean; settings: IntelligentUISettings }> {
    return (
      await this.client.post<{ ok: boolean; settings: IntelligentUISettings }>(
        '/api/settings/intelligent-ui/test'
      )
    ).data;
  }

  /** Replies the user might send next; empty when the helper is off, paused or failing. */
  async suggestedReplies(conversationId: string): Promise<SuggestedReplies> {
    return (
      await this.client.post<SuggestedReplies>(
        `/api/conversations/${encodeURIComponent(conversationId)}/suggested-replies`
      )
    ).data;
  }
}
