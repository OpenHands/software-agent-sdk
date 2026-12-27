/**
 * Conversation manager for handling multiple conversations
 */

import { HttpClient, type CallOptions } from '../client/http-client';
import type { TransportOptions } from '../client/http-client';
import type { CredentialOptions } from '../client/credentials';
import { ConversationClient } from '../client/conversation-client';
import { AgentProfilesClient } from '../client/agent-profiles-client';
import { FileClient } from '../client/file-client';
import { GitClient } from '../client/git-client';
import { HooksClient } from '../client/hooks-client';
import { InitClient } from '../client/init-client';
import { LLMMetadataClient } from '../client/llm-client';
import { MCPClient } from '../client/mcp-client';
import { ProfilesClient } from '../client/profiles-client';
import { MetaProfilesClient } from '../client/meta-profiles-client';
import { ServerClient } from '../client/server-client';
import { SettingsClient } from '../client/settings-client';
import { SharedClient } from '../client/shared-client';
import { SkillsClient } from '../client/skills-client';
import { SubAgentsClient } from '../client/sub-agents-client';
import { ToolClient } from '../client/tool-client';
import { VSCodeClient } from '../client/vscode-client';
import { WorkspacesClient } from '../client/workspaces-client';
import { RemoteConversation } from './remote-conversation';
import { RemoteWorkspace } from '../workspace/remote-workspace';
import {
  ACPAgentConfig,
  ACPConversationInfo,
  ACPConversationSearchResponse,
  ConversationInfo,
  ConversationSearchRequest,
  ConversationSearchResponse,
  CreateACPConversationRequest,
  UpdateConversationRequest,
} from '../models/conversation';
import {
  AgentBase,
  ConversationExecutionStatus,
  ConversationID,
  ModelRouterSelection,
  ModelRouterStatus,
  Success,
} from '../types/base';

export class ACPConversationNamespace {
  constructor(private readonly manager: ConversationManager) {}

  searchConversations(
    options: ConversationSearchRequest = {},
    callOptions?: CallOptions
  ): Promise<ACPConversationSearchResponse> {
    return this.manager.searchACPConversations(options, callOptions);
  }

  countConversations(
    options: { status?: ConversationExecutionStatus; archived?: boolean } = {},
    callOptions?: CallOptions
  ): Promise<number> {
    return this.manager.countACPConversations(options, callOptions);
  }

  getConversations(
    conversationIds: ConversationID[],
    callOptions?: CallOptions
  ): Promise<Array<ACPConversationInfo | null>> {
    return this.manager.getACPConversations(conversationIds, callOptions);
  }

  getAllConversations(callOptions?: CallOptions): Promise<ACPConversationInfo[]> {
    return this.manager.getAllACPConversations(callOptions);
  }

  getConversation(
    conversationId: ConversationID,
    callOptions?: CallOptions
  ): Promise<ACPConversationInfo> {
    return this.manager.getACPConversation(conversationId, callOptions);
  }

  createConversation(
    agent: ACPAgentConfig,
    options: {
      initialMessage?: string;
      maxIterations?: number;
      maxBudgetPerRun?: number | null;
      stuckDetection?: boolean;
      workingDir?: string;
    } = {},
    callOptions?: CallOptions
  ): Promise<ACPConversationInfo> {
    return this.manager.createACPConversation(agent, options, callOptions);
  }
}

export interface ConversationManagerOptions extends CredentialOptions, TransportOptions {
  host: string;
}

export class ConversationManager {
  private readonly client: HttpClient;
  public readonly host: string;
  public readonly apiKey?: string;
  private readonly credentials: CredentialOptions & TransportOptions;
  public readonly server: ServerClient;
  public readonly llm: LLMMetadataClient;
  public readonly profiles: ProfilesClient;
  public readonly agentProfiles: AgentProfilesClient;
  public readonly metaProfiles: MetaProfilesClient;
  public readonly settings: SettingsClient;
  public readonly skills: SkillsClient;
  public readonly subAgents: SubAgentsClient;
  public readonly tools: ToolClient;
  public readonly vscode: VSCodeClient;
  public readonly files: FileClient;
  public readonly workspaces: WorkspacesClient;
  public readonly shared: SharedClient;
  public readonly hooks: HooksClient;
  public readonly mcp: MCPClient;
  public readonly git: GitClient;
  public readonly init: InitClient;
  public readonly acp: ACPConversationNamespace;

  constructor(options: ConversationManagerOptions) {
    this.host = options.host.replace(/\/$/, '');
    this.apiKey = options.apiKey;
    this.credentials = {
      ...(this.apiKey ? { apiKey: this.apiKey } : {}),
      apiKeyProvider: options.apiKeyProvider,
      authScheme: options.authScheme,
      fetch: options.fetch,
    };

    this.client = new HttpClient({
      baseUrl: this.host,
      ...this.credentials,
      timeout: 60000,
    });

    const clientOptions = {
      host: this.host,
      ...this.credentials,
    };

    this.server = new ServerClient(clientOptions);
    this.llm = new LLMMetadataClient(clientOptions);
    this.profiles = new ProfilesClient(clientOptions);
    this.agentProfiles = new AgentProfilesClient(clientOptions);
    this.metaProfiles = new MetaProfilesClient(clientOptions);
    this.settings = new SettingsClient(clientOptions);
    this.skills = new SkillsClient(clientOptions);
    this.subAgents = new SubAgentsClient(clientOptions);
    this.tools = new ToolClient(clientOptions);
    this.vscode = new VSCodeClient(clientOptions);
    this.files = new FileClient(clientOptions);
    this.workspaces = new WorkspacesClient(clientOptions);
    this.shared = new SharedClient(clientOptions);
    this.hooks = new HooksClient(clientOptions);
    this.mcp = new MCPClient(clientOptions);
    this.git = new GitClient(clientOptions);
    this.init = new InitClient(clientOptions);
    this.acp = new ACPConversationNamespace(this);
  }

  /**
   * Search/list conversations
   */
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

  /**
   * Count conversations matching the provided filters.
   */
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

  /**
   * Batch get conversations by ID.
   */
  async getConversations(
    conversationIds: ConversationID[],
    callOptions?: CallOptions
  ): Promise<Array<ConversationInfo | null>> {
    return new ConversationClient({ host: this.host, ...this.credentials }).getConversations(
      conversationIds,
      callOptions
    );
  }

  /**
   * Get all conversations (convenience method)
   */
  async getAllConversations(
    options?: { tag?: string[] },
    callOptions?: CallOptions
  ): Promise<ConversationInfo[]> {
    const conversations: ConversationInfo[] = [];
    let nextPageId: string | undefined;

    do {
      const response = await this.searchConversations(
        {
          page_id: nextPageId,
          limit: 100,
          ...(options?.tag ? { tag: options.tag } : {}),
        },
        callOptions
      );

      conversations.push(...response.items);
      nextPageId = response.next_page_id;
    } while (nextPageId);

    return conversations;
  }

  /**
   * Get a specific conversation by ID
   */
  async getConversation(
    conversationId: ConversationID,
    callOptions?: CallOptions
  ): Promise<ConversationInfo> {
    const response = await this.client.get<ConversationInfo>(
      `/api/conversations/${conversationId}`,
      callOptions
    );
    return response.data;
  }

  /**
   * Create a new conversation
   */
  async createConversation(
    agent: AgentBase,
    options: {
      initialMessage?: string;
      maxIterations?: number;
      maxBudgetPerRun?: number | null;
      stuckDetection?: boolean;
      workingDir?: string;
      userId?: string;
    } = {},
    callOptions?: CallOptions
  ): Promise<RemoteConversation> {
    const workspace = new RemoteWorkspace({
      host: this.host,
      workingDir: options.workingDir || '/tmp',
      ...this.credentials,
    });

    const conversation = new RemoteConversation(agent, workspace, {
      maxIterations: options.maxIterations,
      maxBudgetPerRun: options.maxBudgetPerRun,
      stuckDetection: options.stuckDetection,
      userId: options.userId,
    });

    await conversation.start(
      {
        initialMessage: options.initialMessage,
        maxIterations: options.maxIterations,
        maxBudgetPerRun: options.maxBudgetPerRun,
        stuckDetection: options.stuckDetection,
        userId: options.userId,
      },
      callOptions
    );

    return conversation;
  }

  /**
   * Load an existing conversation
   */
  async loadConversation(
    conversationId: ConversationID,
    workingDir: string = '/tmp',
    callOptions?: CallOptions
  ): Promise<RemoteConversation> {
    const conversationInfo = await this.getConversation(conversationId, callOptions);

    const workspace = new RemoteWorkspace({
      host: this.host,
      workingDir,
      conversationId,
      ...this.credentials,
    });

    const conversation = new RemoteConversation(conversationInfo.agent, workspace, {
      conversationId,
    });

    await conversation.start({}, callOptions);
    return conversation;
  }

  /**
   * Search ACP-capable conversations.
   */
  async searchACPConversations(
    options: ConversationSearchRequest = {},
    callOptions?: CallOptions
  ): Promise<ACPConversationSearchResponse> {
    const response = await this.client.get<ACPConversationSearchResponse>(
      '/api/conversations/search',
      {
        params: options as Record<string, unknown>,
        ...callOptions,
      }
    );
    return response.data;
  }

  /**
   * Count ACP-capable conversations.
   */
  async countACPConversations(
    options: { status?: ConversationExecutionStatus; archived?: boolean } = {},
    callOptions?: CallOptions
  ): Promise<number> {
    const response = await this.client.get<number>('/api/conversations/count', {
      params: options,
      ...callOptions,
    });
    return response.data;
  }

  /**
   * Batch get ACP-capable conversations by ID.
   */
  async getACPConversations(
    conversationIds: ConversationID[],
    callOptions?: CallOptions
  ): Promise<Array<ACPConversationInfo | null>> {
    return new ConversationClient({ host: this.host, ...this.credentials }).getConversations(
      conversationIds,
      callOptions
    );
  }

  /**
   * Get all ACP-capable conversations (convenience method).
   */
  async getAllACPConversations(callOptions?: CallOptions): Promise<ACPConversationInfo[]> {
    const conversations: ACPConversationInfo[] = [];
    let nextPageId: string | undefined;

    do {
      const response = await this.searchACPConversations(
        {
          page_id: nextPageId,
          limit: 100,
        },
        callOptions
      );

      conversations.push(...response.items);
      nextPageId = response.next_page_id;
    } while (nextPageId);

    return conversations;
  }

  /**
   * Get a specific ACP-capable conversation by ID.
   */
  async getACPConversation(
    conversationId: ConversationID,
    callOptions?: CallOptions
  ): Promise<ACPConversationInfo> {
    const response = await this.client.get<ACPConversationInfo>(
      `/api/conversations/${conversationId}`,
      callOptions
    );
    return response.data;
  }

  /**
   * Create a new ACP-capable conversation.
   */
  async createACPConversation(
    agent: ACPAgentConfig,
    options: {
      initialMessage?: string;
      maxIterations?: number;
      maxBudgetPerRun?: number | null;
      stuckDetection?: boolean;
      workingDir?: string;
      userId?: string;
    } = {},
    callOptions?: CallOptions
  ): Promise<ACPConversationInfo> {
    let initialMessage: CreateACPConversationRequest['initial_message'];
    if (options.initialMessage) {
      initialMessage = {
        role: 'user' as const,
        content: [{ type: 'text' as const, text: options.initialMessage }],
      };
    }

    const request: CreateACPConversationRequest = {
      agent,
      initial_message: initialMessage,
      max_iterations: options.maxIterations || 500,
      max_budget_per_run: options.maxBudgetPerRun,
      stuck_detection: options.stuckDetection ?? true,
      workspace: { type: 'local', working_dir: options.workingDir || '/tmp' },
      user_id: options.userId ?? null,
    };

    const response = await this.client.post<ACPConversationInfo>(
      '/api/conversations',
      request,
      callOptions
    );
    return response.data;
  }

  /**
   * Switch a conversation to a named LLM profile.
   */
  async switchProfile(
    conversationId: ConversationID,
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

  /**
   * Return model-router state for a conversation.
   */
  async getModelRouter(
    conversationId: ConversationID,
    callOptions?: CallOptions
  ): Promise<ModelRouterStatus> {
    const response = await this.client.get<ModelRouterStatus>(
      `/api/conversations/${conversationId}/model_router`,
      callOptions
    );
    return response.data;
  }

  /**
   * Add a saved LLM profile as a route to the conversation's model router.
   */
  async addModelRouterRoute(
    conversationId: ConversationID,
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

  /**
   * Update route selection for a RouterLLM-backed conversation.
   */
  async updateModelRouter(
    conversationId: ConversationID,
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

  /**
   * Switch a RouterLLM-backed conversation to a manual route.
   */
  async switchModelRouter(
    conversationId: ConversationID,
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

  /**
   * Return a RouterLLM-backed conversation to automatic routing.
   */
  async resumeAutoModelRouting(
    conversationId: ConversationID,
    callOptions?: CallOptions
  ): Promise<ModelRouterStatus> {
    return this.updateModelRouter(conversationId, { mode: 'auto' }, callOptions);
  }

  /**
   * Switch reasoning effort for a native or ACP conversation. Pass null to
   * clear a native override; ACP requires a non-empty effort value.
   */
  async switchReasoningEffort(
    conversationId: ConversationID,
    effort: string | null,
    callOptions?: CallOptions
  ): Promise<void> {
    await this.client.post<Success>(
      `/api/conversations/${conversationId}/switch_reasoning_effort`,
      { effort },
      callOptions
    );
  }

  /**
   * Delete a conversation
   */
  async deleteConversation(
    conversationId: ConversationID,
    callOptions?: CallOptions
  ): Promise<void> {
    await this.client.delete<Success>(`/api/conversations/${conversationId}`, callOptions);
  }

  /**
   * Update conversation metadata (e.g. title) and resolve with the updated
   * conversation. The PATCH endpoint answers only `Success`, so the
   * conversation is read back after the update.
   */
  async updateConversation(
    conversationId: ConversationID,
    update: UpdateConversationRequest,
    callOptions?: CallOptions
  ): Promise<ConversationInfo> {
    await this.client.patch<Success>(`/api/conversations/${conversationId}`, update, callOptions);
    return this.getConversation(conversationId, callOptions);
  }

  /**
   * Close the manager and cleanup resources
   */
  close(): void {
    this.server.close();
    this.llm.close();
    this.profiles.close();
    this.metaProfiles.close();
    this.settings.close();
    this.skills.close();
    this.subAgents.close();
    this.tools.close();
    this.vscode.close();
    this.files.close();
    this.workspaces.close();
    this.shared.close();
    this.hooks.close();
    this.mcp.close();
    this.client.close();
  }
}
