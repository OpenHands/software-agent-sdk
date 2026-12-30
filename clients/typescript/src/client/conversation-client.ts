import {
  isHttpError,
  RunNotStartedError,
  HttpClient,
  HttpError,
  type FetchLike,
  type CallOptions,
} from './http-client';
import type { ApiKeyProvider, AuthScheme } from './credentials';
import { getCachedAgentServerInfo } from './agent-server-compatibility';
import {
  ConversationExecutionStatus,
  LLM,
  ModelRouterSelection,
  ModelRouterStatus,
  Success,
} from '../types/base';
import type {
  AgentResponseResult,
  AskAgentResponse,
  ConfirmationResponseRequest,
  ConversationEvent,
  ConversationEventCountOptions,
  ConversationEventPage,
  ConversationEventSearchOptions,
  ConversationInfo,
  ConversationRuntimeInfo,
  ConversationSearchRequest,
  ConversationSearchResponse,
  ForkConversationRequest,
  NavigateConversationRequest,
  SetConfirmationPolicyRequest,
  SetSecurityAnalyzerRequest,
  StartGoalRequest,
  UpdateConversationRequest,
  UpdateSecretsRequest,
} from '../models/conversation';
import type { TaskBoard, BoardChange, BoardChangeResult } from '../models/task-board';
import type { ConfirmationPolicyBase } from '../types/base';
import {
  applyConversationTagPatch,
  assertConversationTagPatchApplied,
  type ConversationTagPatch,
  validateConversationTagPatch,
} from './conversation-tags';
import type {
  ReactionEmoji,
  ReactionEvent,
  UserInputAnswer,
  UserInputAnswerEvent,
} from '../events/types';
import type {
  AgentServerBatchEventsResponse,
  AgentServerLoadPluginResponse,
} from '../models/agent-server-api';

export interface ConversationClientOptions {
  host: string;
  apiKey?: string;
  apiKeyProvider?: ApiKeyProvider;
  authScheme?: AuthScheme;
  /** Sends every HTTP request. Defaults to the global `fetch`. */
  fetch?: FetchLike;
  timeout?: number;
}

/**
 * Payload for creating a new conversation.
 *
 * Mutually exclusive sources for the agent:
 * - `agent_profile_id` — stable UUID; server resolves the profile server-side.
 * - `agent` / `agent_settings` — direct agent spec (legacy path).
 *
 * Additional fields (e.g. `initial_message`, `max_iterations`) are forwarded
 * as-is. `agent_profile_id` support lands with SDK PR #3784.
 */
export interface CreateConversationPayload {
  /** Stable UUID of an agent profile to resolve server-side. */
  agent_profile_id?: string;
  agent?: unknown;
  agent_settings?: unknown;
  /** Positive USD limit on accumulated conversation cost; a step may overshoot. */
  max_budget_per_run?: number | null;
  [key: string]: unknown;
}

export interface SendConversationEventOptions {
  run?: boolean;
}

export class ConversationClient {
  public readonly host: string;
  public readonly apiKey?: string;
  private readonly client: HttpClient;

  constructor(options: ConversationClientOptions) {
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

  async createConversation<TConversation = ConversationInfo>(
    payload: CreateConversationPayload,
    callOptions?: CallOptions
  ): Promise<TConversation> {
    try {
      const response = await this.client.post<TConversation>(
        '/api/conversations',
        payload,
        callOptions
      );
      return response.data;
    } catch (error) {
      // A lost response does not mean the create was not applied: the server
      // may have committed it and the initial message may already be running.
      // Re-sending is only safe where the server deduplicates concurrent
      // creates for one id, which it advertises as a capability. There is no
      // caller-supplied id to reconcile against otherwise, and even with one, a
      // server without the capability would double-create on a re-send, so
      // surface the original transport error instead.
      if (
        error instanceof HttpError ||
        typeof payload.conversation_id !== 'string' ||
        !(await this.supportsCreateRetry())
      ) {
        throw error;
      }

      const response = await this.client.post<TConversation>(
        '/api/conversations',
        payload,
        callOptions
      );
      return response.data;
    }
  }

  /**
   * Whether the server deduplicates concurrent creates for one conversation id.
   *
   * A server that cannot be probed is treated as unsupported, so an older or
   * unreachable backend keeps the previous behavior rather than risking a
   * duplicate conversation.
   */
  private async supportsCreateRetry(): Promise<boolean> {
    try {
      const serverInfo = await getCachedAgentServerInfo(this.client);
      return serverInfo.capabilities?.includes('idempotent_conversation_create_v1') === true;
    } catch {
      return false;
    }
  }

  async searchConversations(
    options: ConversationSearchRequest = {},
    callOptions?: CallOptions
  ): Promise<ConversationSearchResponse> {
    const response = await this.client.get<ConversationSearchResponse>(
      '/api/conversations/search',
      {
        params: options as Record<string, unknown>,
        ...callOptions,
      }
    );
    return response.data;
  }

  async countConversations(
    options: { status?: ConversationExecutionStatus; archived?: boolean } = {},
    callOptions?: CallOptions
  ): Promise<number> {
    const response = await this.client.get<number>('/api/conversations/count', {
      params: options as Record<string, unknown>,
      ...callOptions,
    });
    return response.data;
  }

  async getConversations<TConversation = ConversationInfo>(
    conversationIds: string[],
    callOptions?: CallOptions
  ): Promise<Array<TConversation | null>> {
    const conversations: Array<TConversation | null> = [];
    // The Agent Server validates a maximum of 99 IDs per request.
    const batchSize = 99;
    for (let offset = 0; offset < conversationIds.length; offset += batchSize) {
      const response = await this.client.get<Array<TConversation | null>>('/api/conversations', {
        params: { ids: conversationIds.slice(offset, offset + batchSize) },
        ...callOptions,
      });
      conversations.push(...response.data);
    }
    return conversations;
  }

  async getConversation<TConversation = ConversationInfo>(
    conversationId: string,
    callOptions?: CallOptions
  ): Promise<TConversation> {
    const response = await this.client.get<TConversation>(
      `/api/conversations/${conversationId}`,
      callOptions
    );
    return response.data;
  }

  /** List this conversation tree's tasks, optionally checking the expected root. */
  async getTaskBoard(
    conversationId: string,
    rootId?: string,
    callOptions?: CallOptions
  ): Promise<TaskBoard> {
    const response = await this.client.get<TaskBoard>(
      `/api/conversations/${encodeURIComponent(conversationId)}/task-board`,
      { ...callOptions, params: rootId === undefined ? {} : { root_id: rootId } }
    );
    return response.data;
  }

  /** Check applied before working on a task. Losing claims return the current task. */
  async changeTaskBoard(
    conversationId: string,
    rootId: string,
    change: BoardChange,
    callOptions?: CallOptions
  ): Promise<BoardChangeResult> {
    const response = await this.client.post<BoardChangeResult>(
      `/api/conversations/${encodeURIComponent(conversationId)}/task-board`,
      change,
      { ...callOptions, params: { root_id: rootId } }
    );
    return response.data;
  }

  async getRuntime(
    conversationId: string,
    callOptions?: CallOptions
  ): Promise<ConversationRuntimeInfo> {
    const response = await this.client.get<ConversationRuntimeInfo>(
      `/api/conversations/${conversationId}/runtime`,
      callOptions
    );
    return response.data;
  }

  async reprovisionRuntime(
    conversationId: string,
    callOptions?: CallOptions
  ): Promise<ConversationRuntimeInfo> {
    const response = await this.client.post<ConversationRuntimeInfo>(
      `/api/conversations/${conversationId}/runtime/reprovision`,
      {},
      callOptions
    );
    return response.data;
  }

  async archiveConversation(
    conversationId: string,
    callOptions?: CallOptions
  ): Promise<ConversationInfo> {
    const response = await this.client.post<ConversationInfo>(
      `/api/conversations/${conversationId}/archive`,
      {},
      callOptions
    );
    return response.data;
  }

  async unarchiveConversation(
    conversationId: string,
    callOptions?: CallOptions
  ): Promise<ConversationInfo> {
    const response = await this.client.post<ConversationInfo>(
      `/api/conversations/${conversationId}/unarchive`,
      {},
      callOptions
    );
    return response.data;
  }

  async searchEvents(
    conversationId: string,
    options: ConversationEventSearchOptions = {},
    callOptions?: CallOptions
  ): Promise<ConversationEventPage> {
    const response = await this.client.get<ConversationEventPage>(
      `/api/conversations/${conversationId}/events/search`,
      { params: options as Record<string, unknown>, ...callOptions }
    );
    return response.data;
  }

  async getEvent(
    conversationId: string,
    eventId: string,
    callOptions?: CallOptions
  ): Promise<ConversationEvent> {
    const response = await this.client.get<ConversationEvent>(
      `/api/conversations/${conversationId}/events/${eventId}`,
      callOptions
    );
    return response.data;
  }

  async getEvents(
    conversationId: string,
    eventIds: string[],
    callOptions?: CallOptions
  ): Promise<Array<ConversationEvent | null>> {
    return Promise.all(
      eventIds.map(async (eventId) => {
        try {
          return await this.getEvent(conversationId, eventId, callOptions);
        } catch (error) {
          if (error instanceof HttpError && error.status === 404) {
            return null;
          }
          throw error;
        }
      })
    );
  }

  /**
   * Batch-fetch events in one request, preserving input order with `null`
   * for missing ids. Uses the browser-safe `POST .../events/batch` route;
   * the canonical `GET .../events` batch endpoint requires a GET body, which
   * `fetch`/browsers reject, so it is not used here. Servers predating the
   * POST route answer 404/405, which surfaces as an HttpError.
   */
  async batchGetEvents(
    conversationId: string,
    eventIds: string[],
    callOptions?: CallOptions
  ): Promise<AgentServerBatchEventsResponse> {
    const response = await this.client.post<AgentServerBatchEventsResponse>(
      `/api/conversations/${encodeURIComponent(conversationId)}/events/batch`,
      eventIds,
      callOptions
    );
    return response.data;
  }

  /** Load a plugin from the conversation's registered marketplaces. */
  async loadPlugin(
    conversationId: string,
    pluginRef: string,
    callOptions?: CallOptions
  ): Promise<AgentServerLoadPluginResponse> {
    const response = await this.client.post<AgentServerLoadPluginResponse>(
      `/api/conversations/${encodeURIComponent(conversationId)}/load_plugin`,
      { plugin_ref: pluginRef },
      callOptions
    );
    return response.data;
  }

  /**
   * Save an event (normally a user message) in the conversation. With
   * `run: true` (in `options` or the event) the server also starts the run.
   * When the event was saved but the run could not start, this rejects with
   * `RunNotStartedError`: retry {@link runConversation}, not the event.
   */
  async sendEvent(
    conversationId: string,
    event: object,
    options: SendConversationEventOptions = {},
    callOptions?: CallOptions
  ): Promise<void> {
    const body: object & { run?: unknown } = {
      ...event,
      ...(options.run === undefined ? {} : { run: options.run }),
    };
    try {
      await this.client.post(`/api/conversations/${conversationId}/events`, body, callOptions);
    } catch (error) {
      throw body.run === true ? asRunNotStartedError(error) : error;
    }
  }

  /**
   * Put the user's emoji reaction on a message, or take it off with
   * `removed: true`. Without `targetEventId` it goes on the agent's latest
   * message. Does not run the agent.
   */
  async react(
    conversationId: string,
    emoji: ReactionEmoji,
    options: { targetEventId?: string; removed?: boolean } = {},
    callOptions?: CallOptions
  ): Promise<ReactionEvent> {
    const response = await this.client.post<ReactionEvent>(
      `/api/conversations/${conversationId}/reactions`,
      {
        emoji,
        ...(options.targetEventId === undefined ? {} : { target_event_id: options.targetEventId }),
        ...(options.removed === undefined ? {} : { removed: options.removed }),
      },
      callOptions
    );
    return response.data;
  }

  /**
   * Answer the request waiting on the user (today: the agent's `ask_user`
   * question) and run the agent. The answer has MCP elicitation's shape:
   * `accept` with the filled form (for `ask_user`: `choice`, the picked
   * label, and/or `words`), `decline` (the user skips it; the agent decides
   * itself) or `cancel`. The server answers 400 when `requestId` is not the
   * pending request (already answered on the card or in the chat) or the
   * answer does not fit its form, and 409 while the `ask_user` feature is off.
   * A saved answer whose run could not start rejects with
   * `RunNotStartedError`: retry {@link runConversation}, not the answer.
   */
  async answerUserInput(
    conversationId: string,
    requestId: string,
    answer: UserInputAnswer,
    callOptions?: CallOptions
  ): Promise<UserInputAnswerEvent> {
    try {
      const response = await this.client.post<UserInputAnswerEvent>(
        `/api/conversations/${conversationId}/user_input/${encodeURIComponent(requestId)}/answer`,
        answer,
        callOptions
      );
      return response.data;
    } catch (error) {
      throw asRunNotStartedError(error);
    }
  }

  async pauseConversation(conversationId: string, callOptions?: CallOptions): Promise<Success> {
    const response = await this.client.post<Success>(
      `/api/conversations/${conversationId}/pause`,
      {},
      callOptions
    );
    return response.data;
  }

  async interruptConversation(conversationId: string, callOptions?: CallOptions): Promise<Success> {
    const response = await this.client.post<Success>(
      `/api/conversations/${conversationId}/interrupt`,
      {},
      callOptions
    );
    return response.data;
  }

  async runConversation(conversationId: string, callOptions?: CallOptions): Promise<Success> {
    const response = await this.client.post<Success>(
      `/api/conversations/${conversationId}/run`,
      {},
      callOptions
    );
    return response.data;
  }

  /**
   * Start a `/goal` loop inside an existing conversation. The loop runs in the
   * conversation's own history and event stream (it does not fork). The server
   * returns 409 if a run or goal loop is already active and 400 for an invalid
   * objective (e.g. empty); a missing conversation yields 404.
   */
  async startGoal(
    conversationId: string,
    request: StartGoalRequest,
    callOptions?: CallOptions
  ): Promise<Success> {
    const response = await this.client.post<Success>(
      `/api/conversations/${conversationId}/goal`,
      request,
      callOptions
    );
    return response.data;
  }

  /**
   * Stop the active `/goal` loop in this conversation. Cancels only the
   * background goal loop (not the conversation) and records an `interrupted`
   * status so {@link resumeGoal} can continue it. Succeeds even when no loop is
   * running; a missing conversation yields 404.
   */
  async stopGoal(conversationId: string, callOptions?: CallOptions): Promise<Success> {
    const response = await this.client.post<Success>(
      `/api/conversations/${conversationId}/goal/stop`,
      {},
      callOptions
    );
    return response.data;
  }

  /**
   * Resume the last interrupted `/goal` loop in this conversation. The server
   * returns 409 if a run or goal loop is already active and 400 when there is
   * no resumable goal (none started, or it already completed); a missing
   * conversation yields 404.
   */
  async resumeGoal(conversationId: string, callOptions?: CallOptions): Promise<Success> {
    const response = await this.client.post<Success>(
      `/api/conversations/${conversationId}/goal/resume`,
      {},
      callOptions
    );
    return response.data;
  }

  async askAgent(
    conversationId: string,
    question: string,
    callOptions?: CallOptions
  ): Promise<AskAgentResponse> {
    const response = await this.client.post<AskAgentResponse>(
      `/api/conversations/${conversationId}/ask_agent`,
      { question },
      callOptions
    );
    return response.data;
  }

  async getEventCount(
    conversationId: string,
    options: ConversationEventCountOptions = {},
    callOptions?: CallOptions
  ): Promise<number> {
    const response = await this.client.get<number>(
      `/api/conversations/${conversationId}/events/count`,
      { params: options as Record<string, unknown>, ...callOptions }
    );
    return response.data;
  }

  async respondToConfirmation<TResponse = unknown>(
    conversationId: string,
    request: ConfirmationResponseRequest,
    callOptions?: CallOptions
  ): Promise<TResponse> {
    const response = await this.client.post<TResponse>(
      `/api/conversations/${conversationId}/events/respond_to_confirmation`,
      request,
      callOptions
    );
    return response.data;
  }

  /**
   * The agent's final answer: the text of its last `finish` call or, without
   * one, its last message. Empty while the agent has given none.
   */
  async getAgentFinalResponse(
    conversationId: string,
    callOptions?: CallOptions
  ): Promise<AgentResponseResult> {
    const response = await this.client.get<AgentResponseResult>(
      `/api/conversations/${conversationId}/agent_final_response`,
      callOptions
    );
    return response.data;
  }

  async setConfirmationPolicy(
    conversationId: string,
    policyOrRequest: ConfirmationPolicyBase | SetConfirmationPolicyRequest,
    callOptions?: CallOptions
  ): Promise<Success> {
    const request =
      'policy' in policyOrRequest ? policyOrRequest : ({ policy: policyOrRequest } as const);
    const response = await this.client.post<Success>(
      `/api/conversations/${conversationId}/confirmation_policy`,
      request,
      callOptions
    );
    return response.data;
  }

  async condenseConversation(conversationId: string, callOptions?: CallOptions): Promise<Success> {
    const response = await this.client.post<Success>(
      `/api/conversations/${conversationId}/condense`,
      {},
      callOptions
    );
    return response.data;
  }

  async setSecurityAnalyzer(
    conversationId: string,
    securityAnalyzerOrRequest: unknown | SetSecurityAnalyzerRequest | null,
    callOptions?: CallOptions
  ): Promise<Success> {
    const request = isSetSecurityAnalyzerRequest(securityAnalyzerOrRequest)
      ? securityAnalyzerOrRequest
      : { security_analyzer: securityAnalyzerOrRequest };
    const response = await this.client.post<Success>(
      `/api/conversations/${conversationId}/security_analyzer`,
      request,
      callOptions
    );
    return response.data;
  }

  async updateSecrets(
    conversationId: string,
    request: UpdateSecretsRequest,
    callOptions?: CallOptions
  ): Promise<Success> {
    const response = await this.client.post<Success>(
      `/api/conversations/${conversationId}/secrets`,
      request,
      callOptions
    );
    return response.data;
  }

  async forkConversation<TConversation = ConversationInfo>(
    conversationId: string,
    request: ForkConversationRequest = {},
    options: { includeSkills?: boolean } = {},
    callOptions?: CallOptions
  ): Promise<TConversation> {
    const response = await this.client.post<TConversation>(
      `/api/conversations/${conversationId}/fork`,
      request,
      {
        params:
          options.includeSkills === undefined
            ? undefined
            : { include_skills: options.includeSkills },
        ...callOptions,
      }
    );
    return response.data;
  }

  /**
   * Move a conversation's HEAD to an existing event, re-rooting the active
   * branch the agent runs on next. Unlike {@link forkConversation}, this
   * creates no new conversation — all branches stay on disk. Pass
   * `{ event_id: null }` (or an empty request) to select the empty tree.
   *
   * Returns the updated {@link ConversationInfo}, carrying the new
   * `leaf_event_id`. The server answers 404 for an unknown conversation or an
   * unknown `event_id`.
   */
  async navigateConversation<TConversation = ConversationInfo>(
    conversationId: string,
    request: NavigateConversationRequest = {},
    options: { includeSkills?: boolean } = {},
    callOptions?: CallOptions
  ): Promise<TConversation> {
    const response = await this.client.post<TConversation>(
      `/api/conversations/${conversationId}/navigate`,
      request,
      {
        params:
          options.includeSkills === undefined
            ? undefined
            : { include_skills: options.includeSkills },
        ...callOptions,
      }
    );
    return response.data;
  }

  async switchProfile(
    conversationId: string,
    profileName: string,
    callOptions?: CallOptions
  ): Promise<void> {
    await this.client.post<Success>(
      `/api/conversations/${conversationId}/switch_profile`,
      {
        profile_name: profileName,
      },
      callOptions
    );
  }

  async switchLLM(conversationId: string, llm: LLM, callOptions?: CallOptions): Promise<void> {
    await this.client.post<Success>(
      `/api/conversations/${conversationId}/switch_llm`,
      { llm },
      callOptions
    );
  }

  async getModelRouter(
    conversationId: string,
    callOptions?: CallOptions
  ): Promise<ModelRouterStatus> {
    const response = await this.client.get<ModelRouterStatus>(
      `/api/conversations/${conversationId}/model_router`,
      callOptions
    );
    return response.data;
  }

  async addModelRouterRoute(
    conversationId: string,
    profileName: string,
    routeName?: string,
    baseRouteName = 'default',
    callOptions?: CallOptions
  ): Promise<ModelRouterStatus> {
    const response = await this.client.post<ModelRouterStatus>(
      `/api/conversations/${conversationId}/model_router/routes`,
      { profile_name: profileName, route_name: routeName, base_route_name: baseRouteName },
      callOptions
    );
    return response.data;
  }

  async updateModelRouter(
    conversationId: string,
    selection: ModelRouterSelection,
    callOptions?: CallOptions
  ): Promise<ModelRouterStatus> {
    const response = await this.client.patch<ModelRouterStatus>(
      `/api/conversations/${conversationId}/model_router`,
      { selection },
      callOptions
    );
    return response.data;
  }

  async switchModelRouter(
    conversationId: string,
    routeName: string,
    callOptions?: CallOptions
  ): Promise<ModelRouterStatus> {
    return this.updateModelRouter(
      conversationId,
      {
        mode: 'manual',
        manual_route_name: routeName,
      },
      callOptions
    );
  }

  async resumeAutoModelRouting(
    conversationId: string,
    callOptions?: CallOptions
  ): Promise<ModelRouterStatus> {
    return this.updateModelRouter(conversationId, { mode: 'auto' }, callOptions);
  }

  /**
   * Switch reasoning effort for a native or ACP conversation. Pass null to
   * clear a native override; ACP requires a non-empty effort value.
   */
  async switchReasoningEffort(
    conversationId: string,
    effort: string | null,
    callOptions?: CallOptions
  ): Promise<void> {
    await this.client.post<Success>(
      `/api/conversations/${conversationId}/switch_reasoning_effort`,
      {
        effort,
      },
      callOptions
    );
  }

  /**
   * Switch the model of an ACP conversation (the ACP analog of
   * {@link switchLLM}). On a live session the server calls the wrapper's
   * `session/set_model` in place; context is preserved. Before the first run
   * there is no session yet, so the server answers 200 and stores the model for
   * the first session. Non-ACP conversations get 400.
   */
  async switchAcpModel(
    conversationId: string,
    model: string,
    callOptions?: CallOptions
  ): Promise<void> {
    await this.client.post<Success>(
      `/api/conversations/${conversationId}/switch_acp_model`,
      {
        model,
      },
      callOptions
    );
  }

  /**
   * Switch the reasoning effort of an ACP conversation. Live for a started
   * conversation; persisted and applied at session start otherwise. 400 when
   * the current model doesn't offer `effort`.
   * @deprecated Use {@link switchReasoningEffort} on Agent Server v1.69.0 or newer.
   */
  async switchAcpEffort(
    conversationId: string,
    effort: string,
    callOptions?: CallOptions
  ): Promise<void> {
    await this.client.post<Success>(
      `/api/conversations/${conversationId}/switch_acp_effort`,
      {
        effort,
      },
      callOptions
    );
  }

  async deleteConversation(conversationId: string, callOptions?: CallOptions): Promise<void> {
    await this.client.delete<Success>(`/api/conversations/${conversationId}`, callOptions);
  }

  /**
   * Update conversation metadata (e.g. title) and resolve with the updated
   * conversation. The PATCH endpoint answers only `Success`, so the
   * conversation is read back after the update.
   */
  async updateConversation<TConversation = ConversationInfo>(
    conversationId: string,
    update: UpdateConversationRequest,
    callOptions?: CallOptions
  ): Promise<TConversation> {
    await this.client.patch<Success>(`/api/conversations/${conversationId}`, update, callOptions);
    return this.getConversation<TConversation>(conversationId, callOptions);
  }

  /**
   * Set (string) or delete (`null`) some tags and resolve with the
   * conversation as read back; other tags are kept. The server's `PATCH`
   * replaces all tags, so this reads them, merges `patch` and writes the
   * result. That is not atomic: another client's edit made in between is lost.
   * Rejects with `ConversationTagsNotAppliedError` when the read-back does not
   * show an edit, such as a server-owned Projects tag.
   */
  async updateConversationTags(
    conversationId: string,
    patch: ConversationTagPatch,
    callOptions?: CallOptions
  ): Promise<ConversationInfo> {
    validateConversationTagPatch(patch);
    const current = await this.getConversation(conversationId, callOptions);
    if (Object.keys(patch).length === 0) return current;
    const updated = await this.updateConversation(
      conversationId,
      {
        tags: applyConversationTagPatch(current.tags ?? {}, patch),
      },
      callOptions
    );
    assertConversationTagPatchApplied(patch, updated.tags ?? {});
    return updated;
  }

  close(): void {
    this.client.close();
  }
}

function isSetSecurityAnalyzerRequest(value: unknown): value is SetSecurityAnalyzerRequest {
  return typeof value === 'object' && value !== null && 'security_analyzer' in value;
}

/**
 * A 429 from a request that saves input and then starts the run means the
 * input is saved; it becomes a {@link RunNotStartedError}. Other errors are
 * returned unchanged.
 */
function asRunNotStartedError(error: unknown): unknown {
  return isHttpError(error) && error.status === 429 ? new RunNotStartedError(error) : error;
}
