import { HttpClient } from './http-client';

/**
 * The intelligent interface (experimental feature `intelligent_ui`): side
 * models the user picks from their saved LLM profiles, and the niceties the
 * helper model makes. Every route answers 404 while the feature is off.
 */

export type ModelRoleName = 'helper' | 'decisions' | 'oracle';

/**
 * `off`: nothing picked · `default`: the role's own default (decisions:
 * `resolution_judge`) · `missing`: the picked profile was deleted ·
 * `paused`: the helper spent today's limit · `failing`: its last calls failed.
 */
export type ModelRoleStatus = 'off' | 'default' | 'ready' | 'missing' | 'paused' | 'failing';

export interface ModelRoleInfo {
  role: ModelRoleName;
  profile: string | null;
  model: string | null;
  status: ModelRoleStatus;
  /** Typical cost of one use, in US dollars; null when the price is unknown. */
  cost_per_use: number | null;
}

export interface HelperSpend {
  daily_limit: number;
  today_cost: number;
  today_uses: number;
  week_cost: number;
  week_uses: number;
  last_ok_at: string | null;
  last_error: string | null;
  last_error_at: string | null;
}

export interface ModelProfileChoice {
  profile: string;
  model: string;
  cost_per_use: number | null;
}

export interface ModelRolesResponse {
  roles: ModelRoleInfo[];
  helper: HelperSpend;
  /** Every saved LLM profile, cheapest typical use first. */
  choices: ModelProfileChoice[];
}

/** Fields left out keep their value; `null` clears a role. */
export interface ModelRolesUpdate {
  helper?: string | null;
  decisions?: string | null;
  oracle?: string | null;
  helper_daily_limit?: number;
}

export interface SuggestedReplies {
  replies: string[];
  for_event_id: string | null;
  profile: string | null;
  model: string | null;
  cost_per_use: number | null;
}

export interface ModelRolesClientOptions {
  host: string;
  apiKey?: string;
  timeout?: number;
}

export class ModelRolesClient {
  private readonly client: HttpClient;

  constructor(options: ModelRolesClientOptions) {
    this.client = new HttpClient({
      baseUrl: options.host.replace(/\/$/, ''),
      apiKey: options.apiKey,
      timeout: options.timeout || 60000,
    });
  }

  async getModelRoles(): Promise<ModelRolesResponse> {
    return (await this.client.get<ModelRolesResponse>('/api/model-roles')).data;
  }

  async updateModelRoles(update: ModelRolesUpdate): Promise<ModelRolesResponse> {
    return (await this.client.patch<ModelRolesResponse>('/api/model-roles', update)).data;
  }

  /** One tiny call on the helper, even while it is failing. */
  async testHelper(): Promise<{ ok: boolean; roles: ModelRolesResponse }> {
    return (
      await this.client.post<{ ok: boolean; roles: ModelRolesResponse }>(
        '/api/model-roles/helper/test'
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
