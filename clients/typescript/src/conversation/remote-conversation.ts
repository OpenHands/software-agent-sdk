/**
 * Remote conversation implementation
 *
 * This implements the IConversation interface by connecting to a remote OpenHands
 * agent server. It mirrors the Python SDK's RemoteConversation class.
 */

import { HttpClient } from '../client/http-client';
import { WebSocketCallbackClient, ErrorCallbackType } from '../events/websocket-client';
import { RemoteState } from './remote-state';
import { RemoteWorkspace } from '../workspace/remote-workspace';
import {
  ConversationID,
  Message,
  ConversationCallbackType,
  ConfirmationPolicyBase,
  ConversationStats,
  AgentBase,
  SecretValue,
  LLM,
  ModelRouterSelection,
  ModelRouterStatus,
} from '../types/base';
import {
  ConversationInfo,
  MessageDelivery,
  SendMessageRequest,
  ConfirmationResponseRequest,
  CreateConversationRequest,
  UpdateConversationRequest,
  UpdateSecretsRequest,
  AskAgentRequest,
  AskAgentResponse,
  SetSecurityAnalyzerRequest,
  AgentResponseResult,
  ForkConversationRequest,
  NavigateConversationRequest,
  StartGoalRequest,
} from '../models/conversation';
import { IConversation, BaseConversationOptions } from './base';
import { Success } from '../types/base';
import type { HookConfig } from '../hooks';

/**
 * Options for creating a RemoteConversation instance.
 */
export interface RemoteConversationOptions extends BaseConversationOptions {
  /**
   * Positive USD limit on accumulated conversation cost, including earlier runs.
   * Null means unbounded. A completed agent step may overshoot the limit.
   */
  maxBudgetPerRun?: number | null;
  /**
   * Optional user ID to associate with server-side observability traces.
   */
  userId?: string;
  /**
   * Optional hook configuration for this conversation.
   * Hooks are shell scripts that run server-side at key lifecycle events
   * (PreToolUse, PostToolUse, UserPromptSubmit, Stop, etc.).
   */
  hookConfig?: HookConfig;
  /**
   * Optional error callback for non-fatal errors (WebSocket issues, state update failures).
   * If not provided, these errors are silently ignored.
   */
  onError?: ErrorCallbackType;
}

/**
 * Remote conversation implementation that connects to an OpenHands agent server.
 *
 * RemoteConversation provides access to a conversation running on a remote
 * OpenHands agent server. This is the recommended approach for production deployments
 * as it provides better isolation and security.
 *
 * Example:
 * ```typescript
 * const workspace = new RemoteWorkspace({
 *   host: 'https://agent-server.example.com',
 *   workingDir: '/workspace',
 *   apiKey: 'your-api-key'
 * });
 * const conversation = new RemoteConversation(agent, workspace, {
 *   callback: (event) => console.log(event)
 * });
 * await conversation.start({ initialMessage: 'Hello!' });
 * await conversation.run();
 * await conversation.close();
 * ```
 */
export class RemoteConversation implements IConversation {
  public readonly agent: AgentBase;
  private _workspace: RemoteWorkspace;
  private _conversationId?: string;
  private _state?: RemoteState;
  private client: HttpClient;
  private wsClient?: WebSocketCallbackClient;
  private callback?: ConversationCallbackType;
  private onError?: ErrorCallbackType;
  private hookConfig?: HookConfig;
  private userId?: string;
  private maxIterations?: number;
  private maxBudgetPerRun?: number | null;
  private stuckDetection?: boolean;

  constructor(
    agent: AgentBase,
    workspace: RemoteWorkspace,
    options: RemoteConversationOptions = {}
  ) {
    this.agent = agent;
    this._workspace = workspace;
    this.callback = options.callback;
    this.onError = options.onError;
    this._conversationId = options.conversationId;
    this.hookConfig = options.hookConfig;
    this.userId = options.userId;
    this.maxIterations = options.maxIterations;
    this.maxBudgetPerRun = options.maxBudgetPerRun;
    this.stuckDetection = options.stuckDetection;

    this.client = new HttpClient({
      baseUrl: workspace.host,
      apiKey: workspace.apiKey,
      apiKeyProvider: workspace.apiKeyProvider,
      authScheme: workspace.authScheme,
      timeout: 60000,
    });
  }

  get workspace(): RemoteWorkspace {
    return this._workspace;
  }

  get id(): ConversationID {
    if (!this._conversationId) {
      throw new Error('Conversation ID not set. Call start() to initialize the conversation.');
    }
    return this._conversationId;
  }

  get state(): RemoteState {
    if (!this._state) {
      if (!this._conversationId) {
        throw new Error(
          'Conversation not initialized. Call start() to initialize the conversation.'
        );
      }
      this._state = new RemoteState(this.client, this._conversationId);
    }
    return this._state;
  }

  async start(
    options: {
      initialMessage?: string;
      maxIterations?: number;
      maxBudgetPerRun?: number | null;
      stuckDetection?: boolean;
      hookConfig?: HookConfig;
      userId?: string;
    } = {}
  ): Promise<void> {
    if (this._conversationId) {
      // Existing conversation - verify it exists and use its actual workspace.
      const { data } = await this.client.get<ConversationInfo>(
        `/api/conversations/${this._conversationId}`
      );
      this.bindConversationWorkspace(data);
      return;
    }

    // Create new conversation
    let initialMessage: Message | undefined;
    if (options.initialMessage) {
      initialMessage = {
        role: 'user',
        content: [{ type: 'text', text: options.initialMessage }],
      };
    }

    // Start options take precedence over the constructor options
    const hookConfig = options.hookConfig ?? this.hookConfig ?? undefined;
    const userId = options.userId ?? this.userId ?? undefined;

    const request: CreateConversationRequest = {
      agent: this.agent,
      initial_message: initialMessage,
      max_iterations: options.maxIterations || this.maxIterations || 500,
      max_budget_per_run:
        options.maxBudgetPerRun !== undefined ? options.maxBudgetPerRun : this.maxBudgetPerRun,
      stuck_detection: options.stuckDetection ?? this.stuckDetection ?? true,
      workspace: { type: 'local', working_dir: this.workspace.workingDir },
      hook_config: hookConfig ?? null,
      user_id: userId ?? null,
    };

    const response = await this.client.post<ConversationInfo>('/api/conversations', request);
    const conversationInfo = response.data;
    this._conversationId = conversationInfo.id;
    this.bindConversationWorkspace(conversationInfo);
  }

  private getConversationWorkingDir(conversationInfo: ConversationInfo): string {
    const workspace = conversationInfo.workspace;
    return workspace &&
      typeof workspace === 'object' &&
      'working_dir' in workspace &&
      typeof workspace.working_dir === 'string'
      ? workspace.working_dir
      : this.workspace.workingDir;
  }

  private bindConversationWorkspace(conversationInfo: ConversationInfo): void {
    this._workspace = new RemoteWorkspace({
      host: this.workspace.host,
      workingDir: this.getConversationWorkingDir(conversationInfo),
      apiKey: this.workspace.apiKey,
      apiKeyProvider: this.workspace.apiKeyProvider,
      authScheme: this.workspace.authScheme,
      conversationId: conversationInfo.id,
    });
  }

  /**
   * Load hooks configuration from the server workspace.
   *
   * This calls the server's hooks endpoint to read `.openhands/hooks.json`
   * from the project directory.
   *
   * @param projectDir - Optional project directory path. Defaults to the workspace working dir.
   * @returns The hook configuration, or null if no hooks are configured.
   */
  async loadHooks(projectDir?: string): Promise<HookConfig | null> {
    const response = await this.client.post<{ hook_config: HookConfig | null }>('/api/hooks', {
      project_dir: projectDir ?? this.workspace.workingDir,
    });
    return response.data.hook_config;
  }

  /**
   * Get the hook configuration for this conversation from the server.
   *
   * Fetches the current conversation info and returns the hook_config field.
   *
   * @returns The hook configuration, or null if no hooks are configured.
   */
  async getHookConfig(): Promise<HookConfig | null> {
    const response = await this.client.get<ConversationInfo>(`/api/conversations/${this.id}`);
    return response.data.hook_config ?? null;
  }

  async conversationStats(): Promise<ConversationStats> {
    const response = await this.client.get<ConversationInfo>(`/api/conversations/${this.id}`);
    const stats = response.data.stats ?? response.data.conversation_stats;
    if (!stats) {
      throw new Error('No conversation stats available');
    }
    return stats;
  }

  /**
   * Send a message. `delivery` decides when a working agent gets it; see
   * {@link MessageDelivery}. The server default is `steer`.
   */
  async sendMessage(
    message: string | Message,
    options: { delivery?: MessageDelivery } = {}
  ): Promise<void> {
    let messageContent: SendMessageRequest;

    if (typeof message === 'string') {
      messageContent = {
        role: 'user',
        content: [{ type: 'text', text: message }],
        run: false,
      };
    } else {
      messageContent = {
        role: 'user',
        content: message.content,
        run: false,
      };
    }

    if (options.delivery !== undefined) {
      messageContent.delivery = options.delivery;
    }
    await this.client.post(`/api/conversations/${this.id}/events`, messageContent);
  }

  async run(): Promise<void> {
    await this.client.post(`/api/conversations/${this.id}/run`);
  }

  async pause(): Promise<void> {
    await this.client.post(`/api/conversations/${this.id}/pause`);
  }

  async setConfirmationPolicy(policy: ConfirmationPolicyBase): Promise<void> {
    await this.client.post(`/api/conversations/${this.id}/confirmation_policy`, { policy });
  }

  async sendConfirmationResponse(accept: boolean, reason?: string): Promise<void> {
    const request: ConfirmationResponseRequest = { accept, reason };
    await this.client.post(`/api/conversations/${this.id}/events/respond_to_confirmation`, request);
  }

  async setTitle(title: string): Promise<void> {
    const request: UpdateConversationRequest = { title };
    await this.client.patch(`/api/conversations/${this.id}`, request);
  }

  /**
   * Ask the agent a simple question without affecting conversation state.
   * This is useful for getting quick answers or clarifications.
   */
  async askAgent(question: string): Promise<string> {
    const request: AskAgentRequest = { question };
    const response = await this.client.post<AskAgentResponse>(
      `/api/conversations/${this.id}/ask_agent`,
      request
    );
    return response.data.response;
  }

  /**
   * Get the agent's final response text for this conversation.
   */
  async getAgentFinalResponse(): Promise<string> {
    const response = await this.client.get<AgentResponseResult>(
      `/api/conversations/${this.id}/agent_final_response`
    );
    return response.data.response;
  }

  /**
   * Switch the conversation to a named LLM profile.
   */
  async switchProfile(profileName: string): Promise<void> {
    await this.client.post(`/api/conversations/${this.id}/switch_profile`, {
      profile_name: profileName,
    });
  }

  /**
   * Swap the conversation's LLM to a caller-supplied object. For app-servers
   * that own the LLM directly and don't push profiles to the agent-server's
   * filesystem.
   */
  async switchLlm(llm: LLM): Promise<void> {
    await this.client.post(`/api/conversations/${this.id}/switch_llm`, { llm });
  }

  /**
   * Return model-router state for this conversation.
   */
  async getModelRouter(): Promise<ModelRouterStatus> {
    const response = await this.client.get<ModelRouterStatus>(
      `/api/conversations/${this.id}/model_router`
    );
    return response.data;
  }

  /**
   * Add a saved LLM profile as a route to this conversation's model router.
   */
  async addModelRouterRoute(
    profileName: string,
    routeName?: string,
    baseRouteName = 'default'
  ): Promise<ModelRouterStatus> {
    const response = await this.client.post<ModelRouterStatus>(
      `/api/conversations/${this.id}/model_router/routes`,
      { profile_name: profileName, route_name: routeName, base_route_name: baseRouteName }
    );
    return response.data;
  }

  /**
   * Update route selection for this RouterLLM-backed conversation.
   */
  async updateModelRouter(selection: ModelRouterSelection): Promise<ModelRouterStatus> {
    const response = await this.client.patch<ModelRouterStatus>(
      `/api/conversations/${this.id}/model_router`,
      { selection }
    );
    return response.data;
  }

  /**
   * Switch a RouterLLM-backed conversation to a manual route.
   */
  async switchModelRouter(routeName: string): Promise<ModelRouterStatus> {
    return this.updateModelRouter({
      mode: 'manual',
      manual_route_name: routeName,
    });
  }

  /**
   * Return a RouterLLM-backed conversation to automatic routing.
   */
  async resumeAutoModelRouting(): Promise<ModelRouterStatus> {
    return this.updateModelRouter({ mode: 'auto' });
  }

  /**
   * Switch this conversation's reasoning effort. Pass null to clear a native
   * override; ACP requires a non-empty effort value.
   */
  async switchReasoningEffort(effort: string | null): Promise<void> {
    await this.client.post(`/api/conversations/${this.id}/switch_reasoning_effort`, { effort });
  }

  /**
   * Switch the model of an ACP conversation (the ACP analog of
   * {@link switchLlm}). On a live session the server calls the wrapper's
   * `session/set_model` in place with context preserved. Before the first run
   * there is no session yet, so the server answers 200 and stores the model for
   * the first session. Non-ACP conversations get 400.
   */
  async switchAcpModel(model: string): Promise<void> {
    await this.client.post(`/api/conversations/${this.id}/switch_acp_model`, { model });
  }

  /**
   * Switch this ACP conversation's effort through the legacy endpoint.
   * @deprecated Use {@link switchReasoningEffort} on Agent Server v1.69.0 or newer.
   */
  async switchAcpEffort(effort: string): Promise<void> {
    await this.client.post(`/api/conversations/${this.id}/switch_acp_effort`, { effort });
  }

  /**
   * Start a `/goal` loop inside this conversation: the agent pursues the
   * objective and is re-prompted after each run until a judge marks it done or
   * `maxIterations` is reached. The loop runs in this conversation's history and
   * event stream — it does not fork. Throws on 409 if a run or goal loop is
   * already active, and on 400 for an invalid objective (e.g. empty).
   */
  async startGoal(objective: string, maxIterations?: number): Promise<void> {
    const request: StartGoalRequest = { objective };
    if (maxIterations !== undefined) {
      request.max_iterations = maxIterations;
    }
    await this.client.post(`/api/conversations/${this.id}/goal`, request);
  }

  /**
   * Stop the active `/goal` loop in this conversation. Cancels only the
   * background goal loop (not the conversation) and records an `interrupted`
   * status so {@link resumeGoal} can continue it. Succeeds even when no loop is
   * currently running.
   */
  async stopGoal(): Promise<void> {
    await this.client.post(`/api/conversations/${this.id}/goal/stop`, {});
  }

  /**
   * Resume the last interrupted `/goal` loop in this conversation, continuing
   * from the iteration it had reached. Throws on 409 if a run or goal loop is
   * already active, and on 400 when there is no resumable goal.
   */
  async resumeGoal(): Promise<void> {
    await this.client.post(`/api/conversations/${this.id}/goal/resume`, {});
  }

  /**
   * Fork the current conversation and return a new RemoteConversation instance.
   */
  async fork(
    request: ForkConversationRequest = {},
    options: { includeSkills?: boolean } = {}
  ): Promise<RemoteConversation> {
    const response = await this.client.post<ConversationInfo>(
      `/api/conversations/${this.id}/fork`,
      request,
      {
        params:
          options.includeSkills === undefined
            ? undefined
            : { include_skills: options.includeSkills },
      }
    );

    const forkWorkspace = new RemoteWorkspace({
      host: this.workspace.host,
      workingDir: this.getConversationWorkingDir(response.data),
      apiKey: this.workspace.apiKey,
      apiKeyProvider: this.workspace.apiKeyProvider,
      authScheme: this.workspace.authScheme,
      conversationId: response.data.id,
    });

    return new RemoteConversation(response.data.agent, forkWorkspace, {
      conversationId: response.data.id,
      callback: this.callback,
      onError: this.onError,
      hookConfig: response.data.hook_config ?? this.hookConfig,
    });
  }

  /**
   * Move this conversation's HEAD to an existing event, re-rooting the active
   * branch in place. Unlike {@link fork}, this creates no new conversation —
   * all branches stay on disk and only the branch the agent runs on next
   * changes. Pass `null` to select the empty tree (a deliberate new root).
   *
   * The cached state is refreshed afterwards so a subsequent `state` read
   * reflects the new HEAD — `leaf_event_id` is not broadcast over the
   * WebSocket. Throws on 404 if the server rejects the event id.
   */
  async navigateTo(eventId: string | null): Promise<void> {
    const request: NavigateConversationRequest = { event_id: eventId };
    await this.client.post(`/api/conversations/${this.id}/navigate`, request);
    await this.state.refresh();
  }

  /**
   * Download the persisted conversation trajectory as a ZIP blob.
   */
  async downloadTrajectory(): Promise<Blob> {
    const response = await this.client.get<Blob>(`/api/file/download-trajectory/${this.id}`, {
      responseType: 'blob',
    });
    return response.data;
  }

  /**
   * Force condensation of the conversation history.
   * This can help reduce memory usage for long conversations.
   */
  async condense(): Promise<void> {
    await this.client.post<Success>(`/api/conversations/${this.id}/condense`);
  }

  /**
   * Set the security analyzer for the conversation.
   * The security analyzer evaluates action risks.
   */
  async setSecurityAnalyzer(securityAnalyzer: unknown | null): Promise<void> {
    const request: SetSecurityAnalyzerRequest = { security_analyzer: securityAnalyzer };
    await this.client.post(`/api/conversations/${this.id}/security_analyzer`, request);
  }

  async updateSecrets(secrets: Record<string, SecretValue>): Promise<void> {
    // Convert SecretValue functions to StaticSecret objects
    const secretObjects: Record<string, { kind: 'StaticSecret'; value: string }> = {};
    for (const [key, value] of Object.entries(secrets)) {
      secretObjects[key] = {
        kind: 'StaticSecret',
        value: typeof value === 'function' ? value() : value,
      };
    }

    const request: UpdateSecretsRequest = { secrets: secretObjects };
    await this.client.post(`/api/conversations/${this.id}/secrets`, request);
  }

  async startWebSocketClient(): Promise<void> {
    if (this.wsClient) {
      return;
    }

    const reportError = (error: Error): void => {
      if (this.onError) {
        this.onError(error);
      }
    };

    // Create combined callback that handles both user callback and state updates
    const combinedCallback: ConversationCallbackType = (event) => {
      // Add event to the events list
      this.state.events.addEvent(event).catch((error) => {
        reportError(
          error instanceof Error ? error : new Error(`Error adding event to events list: ${error}`)
        );
      });

      // Update state if it's a state update event
      const stateCallback = this.state.createStateUpdateCallback(this.onError);
      stateCallback(event);

      // Call user callback if provided
      if (this.callback) {
        this.callback(event);
      }
    };

    this.wsClient = new WebSocketCallbackClient({
      host: this.workspace.host,
      conversationId: this.id,
      callback: combinedCallback,
      apiKey: this.workspace.apiKey,
      apiKeyProvider: this.workspace.apiKeyProvider,
      authScheme: this.workspace.authScheme,
      onError: this.onError,
    });

    this.wsClient.start();
  }

  async stopWebSocketClient(): Promise<void> {
    if (this.wsClient) {
      this.wsClient.stop();
      this.wsClient = undefined;
    }
  }

  async close(): Promise<void> {
    await this.stopWebSocketClient();
    this.client.close();
    this.workspace.close();
  }
}
