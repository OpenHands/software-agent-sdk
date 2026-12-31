/**
 * Remote conversation implementation
 *
 * This implements the IConversation interface by connecting to a remote OpenHands
 * agent server. It mirrors the Python SDK's RemoteConversation class.
 */

import { HttpClient, type CallOptions } from '../client/http-client';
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
import type { HooksResponse } from '../models/api';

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
      fetch: workspace.fetch,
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
    } = {},
    callOptions?: CallOptions
  ): Promise<void> {
    if (this._conversationId) {
      // Existing conversation - verify it exists and use its actual workspace.
      const { data } = await this.client.get<ConversationInfo>(
        `/api/conversations/${this._conversationId}`,
        callOptions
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

    const response = await this.client.post<ConversationInfo>(
      '/api/conversations',
      request,
      callOptions
    );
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
      fetch: this.workspace.fetch,
      conversationId: conversationInfo.id,
    });
  }

  /**
   * Load hooks configuration from the server workspace.
   *
   * Use loadHooksWithErrors to inspect per-source load failures before
   * applying the hook configuration.
   *
   * @param projectDir - Optional project directory path. Defaults to the workspace working dir.
   * @returns The hook configuration, or null if no hooks were loaded.
   */
  async loadHooks(projectDir?: string, callOptions?: CallOptions): Promise<HookConfig | null> {
    return (await this.loadHooksWithErrors(projectDir, callOptions)).hook_config ?? null;
  }

  /**
   * Load the available project and user hooks together with any source errors.
   * Older agent servers may omit the errors field.
   */
  async loadHooksWithErrors(
    projectDir?: string,
    callOptions?: CallOptions
  ): Promise<HooksResponse> {
    const response = await this.client.post<HooksResponse>(
      '/api/hooks',
      {
        project_dir: projectDir ?? this.workspace.workingDir,
      },
      callOptions
    );
    return response.data;
  }

  /**
   * Get the hook configuration for this conversation from the server.
   *
   * Fetches the current conversation info and returns the hook_config field.
   *
   * @returns The hook configuration, or null if no hooks are configured.
   */
  async getHookConfig(callOptions?: CallOptions): Promise<HookConfig | null> {
    const response = await this.client.get<ConversationInfo>(
      `/api/conversations/${this.id}`,
      callOptions
    );
    return response.data.hook_config ?? null;
  }

  async conversationStats(callOptions?: CallOptions): Promise<ConversationStats> {
    const response = await this.client.get<ConversationInfo>(
      `/api/conversations/${this.id}`,
      callOptions
    );
    const stats = response.data.stats ?? response.data.conversation_stats;
    if (!stats) {
      throw new Error('No conversation stats available');
    }
    return stats;
  }

  async sendMessage(message: string | Message, callOptions?: CallOptions): Promise<void> {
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

    await this.client.post(`/api/conversations/${this.id}/events`, messageContent, callOptions);
  }

  async run(callOptions?: CallOptions): Promise<void> {
    await this.client.post(`/api/conversations/${this.id}/run`, undefined, callOptions);
  }

  async pause(callOptions?: CallOptions): Promise<void> {
    await this.client.post(`/api/conversations/${this.id}/pause`, undefined, callOptions);
  }

  async setConfirmationPolicy(
    policy: ConfirmationPolicyBase,
    callOptions?: CallOptions
  ): Promise<void> {
    await this.client.post(
      `/api/conversations/${this.id}/confirmation_policy`,
      { policy },
      callOptions
    );
  }

  async sendConfirmationResponse(
    accept: boolean,
    reason?: string,
    callOptions?: CallOptions
  ): Promise<void> {
    const request: ConfirmationResponseRequest = { accept, reason };
    await this.client.post(
      `/api/conversations/${this.id}/events/respond_to_confirmation`,
      request,
      callOptions
    );
  }

  async setTitle(title: string, callOptions?: CallOptions): Promise<void> {
    const request: UpdateConversationRequest = { title };
    await this.client.patch(`/api/conversations/${this.id}`, request, callOptions);
  }

  /**
   * Ask the agent a simple question without affecting conversation state.
   * This is useful for getting quick answers or clarifications.
   */
  async askAgent(question: string, callOptions?: CallOptions): Promise<string> {
    const request: AskAgentRequest = { question };
    const response = await this.client.post<AskAgentResponse>(
      `/api/conversations/${this.id}/ask_agent`,
      request,
      callOptions
    );
    return response.data.response;
  }

  /**
   * Get the agent's final response text for this conversation.
   */
  async getAgentFinalResponse(callOptions?: CallOptions): Promise<string> {
    const response = await this.client.get<AgentResponseResult>(
      `/api/conversations/${this.id}/agent_final_response`,
      callOptions
    );
    return response.data.response;
  }

  /**
   * Switch the conversation to a named LLM profile.
   */
  async switchProfile(profileName: string, callOptions?: CallOptions): Promise<void> {
    await this.client.post(
      `/api/conversations/${this.id}/switch_profile`,
      {
        profile_name: profileName,
      },
      callOptions
    );
  }

  /**
   * Swap the conversation's LLM to a caller-supplied object. For app-servers
   * that own the LLM directly and don't push profiles to the agent-server's
   * filesystem.
   */
  async switchLlm(llm: LLM, callOptions?: CallOptions): Promise<void> {
    await this.client.post(`/api/conversations/${this.id}/switch_llm`, { llm }, callOptions);
  }

  /**
   * Return model-router state for this conversation.
   */
  async getModelRouter(callOptions?: CallOptions): Promise<ModelRouterStatus> {
    const response = await this.client.get<ModelRouterStatus>(
      `/api/conversations/${this.id}/model_router`,
      callOptions
    );
    return response.data;
  }

  /**
   * Add a saved LLM profile as a route to this conversation's model router.
   */
  async addModelRouterRoute(
    profileName: string,
    routeName?: string,
    baseRouteName = 'default',
    callOptions?: CallOptions
  ): Promise<ModelRouterStatus> {
    const response = await this.client.post<ModelRouterStatus>(
      `/api/conversations/${this.id}/model_router/routes`,
      { profile_name: profileName, route_name: routeName, base_route_name: baseRouteName },
      callOptions
    );
    return response.data;
  }

  /**
   * Update route selection for this RouterLLM-backed conversation.
   */
  async updateModelRouter(
    selection: ModelRouterSelection,
    callOptions?: CallOptions
  ): Promise<ModelRouterStatus> {
    const response = await this.client.patch<ModelRouterStatus>(
      `/api/conversations/${this.id}/model_router`,
      { selection },
      callOptions
    );
    return response.data;
  }

  /**
   * Switch a RouterLLM-backed conversation to a manual route.
   */
  async switchModelRouter(
    routeName: string,
    callOptions?: CallOptions
  ): Promise<ModelRouterStatus> {
    return this.updateModelRouter(
      {
        mode: 'manual',
        manual_route_name: routeName,
      },
      callOptions
    );
  }

  /**
   * Return a RouterLLM-backed conversation to automatic routing.
   */
  async resumeAutoModelRouting(callOptions?: CallOptions): Promise<ModelRouterStatus> {
    return this.updateModelRouter({ mode: 'auto' }, callOptions);
  }

  /**
   * Switch this conversation's reasoning effort. Pass null to clear a native
   * override; ACP requires a non-empty effort value.
   */
  async switchReasoningEffort(effort: string | null, callOptions?: CallOptions): Promise<void> {
    await this.client.post(
      `/api/conversations/${this.id}/switch_reasoning_effort`,
      { effort },
      callOptions
    );
  }

  /**
   * Switch the model of an ACP conversation (the ACP analog of
   * {@link switchLlm}). On a live session the server calls the wrapper's
   * `session/set_model` in place with context preserved. Before the first run
   * there is no session yet, so the server answers 200 and stores the model for
   * the first session. Non-ACP conversations get 400.
   */
  async switchAcpModel(model: string, callOptions?: CallOptions): Promise<void> {
    await this.client.post(
      `/api/conversations/${this.id}/switch_acp_model`,
      { model },
      callOptions
    );
  }

  /**
   * Switch this ACP conversation's effort through the legacy endpoint.
   * @deprecated Use {@link switchReasoningEffort} on Agent Server v1.69.0 or newer.
   */
  async switchAcpEffort(effort: string, callOptions?: CallOptions): Promise<void> {
    await this.client.post(
      `/api/conversations/${this.id}/switch_acp_effort`,
      { effort },
      callOptions
    );
  }

  /**
   * Start a `/goal` loop inside this conversation: the agent pursues the
   * objective and is re-prompted after each run until a judge marks it done or
   * `maxIterations` is reached. The loop runs in this conversation's history and
   * event stream — it does not fork. Throws on 409 if a run or goal loop is
   * already active, and on 400 for an invalid objective (e.g. empty).
   */
  async startGoal(
    objective: string,
    maxIterations?: number,
    callOptions?: CallOptions
  ): Promise<void> {
    const request: StartGoalRequest = { objective };
    if (maxIterations !== undefined) {
      request.max_iterations = maxIterations;
    }
    await this.client.post(`/api/conversations/${this.id}/goal`, request, callOptions);
  }

  /**
   * Stop the active `/goal` loop in this conversation. Cancels only the
   * background goal loop (not the conversation) and records an `interrupted`
   * status so {@link resumeGoal} can continue it. Succeeds even when no loop is
   * currently running.
   */
  async stopGoal(callOptions?: CallOptions): Promise<void> {
    await this.client.post(`/api/conversations/${this.id}/goal/stop`, {}, callOptions);
  }

  /**
   * Resume the last interrupted `/goal` loop in this conversation, continuing
   * from the iteration it had reached. Throws on 409 if a run or goal loop is
   * already active, and on 400 when there is no resumable goal.
   */
  async resumeGoal(callOptions?: CallOptions): Promise<void> {
    await this.client.post(`/api/conversations/${this.id}/goal/resume`, {}, callOptions);
  }

  /**
   * Fork the current conversation and return a new RemoteConversation instance.
   */
  async fork(
    request: ForkConversationRequest = {},
    options: { includeSkills?: boolean } = {},
    callOptions?: CallOptions
  ): Promise<RemoteConversation> {
    const response = await this.client.post<ConversationInfo>(
      `/api/conversations/${this.id}/fork`,
      request,
      {
        params:
          options.includeSkills === undefined
            ? undefined
            : { include_skills: options.includeSkills },
        ...callOptions,
      }
    );

    const forkWorkspace = new RemoteWorkspace({
      host: this.workspace.host,
      workingDir: this.getConversationWorkingDir(response.data),
      apiKey: this.workspace.apiKey,
      apiKeyProvider: this.workspace.apiKeyProvider,
      authScheme: this.workspace.authScheme,
      fetch: this.workspace.fetch,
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
  async navigateTo(eventId: string | null, callOptions?: CallOptions): Promise<void> {
    const request: NavigateConversationRequest = { event_id: eventId };
    await this.client.post(`/api/conversations/${this.id}/navigate`, request, callOptions);
    await this.state.refresh(callOptions);
  }

  /**
   * Download the persisted conversation trajectory as a ZIP blob.
   */
  async downloadTrajectory(callOptions?: CallOptions): Promise<Blob> {
    const response = await this.client.get<Blob>(`/api/file/download-trajectory/${this.id}`, {
      responseType: 'blob',
      ...callOptions,
    });
    return response.data;
  }

  /**
   * Force condensation of the conversation history.
   * This can help reduce memory usage for long conversations.
   */
  async condense(callOptions?: CallOptions): Promise<void> {
    await this.client.post<Success>(
      `/api/conversations/${this.id}/condense`,
      undefined,
      callOptions
    );
  }

  /**
   * Set the security analyzer for the conversation.
   * The security analyzer evaluates action risks.
   */
  async setSecurityAnalyzer(
    securityAnalyzer: unknown | null,
    callOptions?: CallOptions
  ): Promise<void> {
    const request: SetSecurityAnalyzerRequest = { security_analyzer: securityAnalyzer };
    await this.client.post(`/api/conversations/${this.id}/security_analyzer`, request, callOptions);
  }

  async updateSecrets(
    secrets: Record<string, SecretValue>,
    callOptions?: CallOptions
  ): Promise<void> {
    // Convert SecretValue functions to StaticSecret objects
    const secretObjects: Record<string, { kind: 'StaticSecret'; value: string }> = {};
    for (const [key, value] of Object.entries(secrets)) {
      secretObjects[key] = {
        kind: 'StaticSecret',
        value: typeof value === 'function' ? value() : value,
      };
    }

    const request: UpdateSecretsRequest = { secrets: secretObjects };
    await this.client.post(`/api/conversations/${this.id}/secrets`, request, callOptions);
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
