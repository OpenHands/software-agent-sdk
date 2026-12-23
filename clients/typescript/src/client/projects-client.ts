import { HttpClient, type FetchLike, type CallOptions } from './http-client';
import type { ApiKeyProvider, AuthScheme } from './credentials';
import type { MetricsSnapshot, StartConversationRequest } from '../generated/agent-server-schema';

/**
 * Projects (`/api/projects`): a named group of conversations led by an
 * optional coordinator conversation, with the project's files (artifacts) and
 * memory. A conversation belongs to a project when its `project` tag holds the
 * project's id in plain hex.
 *
 * Projects is an experimental feature (`projects` under
 * `/api/settings/experimental`). While it is off, and on servers without
 * Projects, every route answers 404.
 */

export interface ProjectsClientOptions {
  host: string;
  apiKey?: string;
  apiKeyProvider?: ApiKeyProvider;
  authScheme?: AuthScheme;
  /** Sends every HTTP request. Defaults to the global `fetch`. */
  fetch?: FetchLike;
  timeout?: number;
}

export interface Project {
  id: string;
  name: string;
  description: string;
  /** The conversation the user mainly talks to; it is also a member. */
  coordinator_conversation_id: string | null;
  /** Agent profile the project's workers start from. Unset, the active one. */
  worker_agent_profile_id: string | null;
  created_at: string;
  updated_at: string;
}

export interface ProjectsListResponse {
  projects: Project[];
}

/** What a project needs from the user, counted over its conversations. */
export interface ProjectSummary {
  project_id: string;
  /** Conversations, the coordinator included, that need the user or ask something. */
  needs_you: number;
  /** Conversations that are running. */
  working: number;
  /** The latest of the project's and its conversations' `updated_at`. */
  last_active_at: string;
}

export interface ProjectSummariesResponse {
  summaries: ProjectSummary[];
}

/** What a conversation needs from the user, most urgent first. */
export const PROJECT_ATTENTION_ORDER = [
  'needs_you',
  'asking',
  'working',
  'idle',
  'resolved',
] as const;

export type ProjectAttention = (typeof PROJECT_ATTENTION_ORDER)[number];

export interface ProjectConversation {
  conversation_id: string;
  title: string | null;
  execution_status: string;
  attention: ProjectAttention;
  /** Who resolved it: the user, or the server on a high critic score. */
  resolved: 'user' | 'auto' | null;
  /** Why the server resolved it, such as `0.95 critic`. */
  resolve_note?: string | null;
  /** How the agent's last run ended: `asking` when its final message waits on the user. */
  turn: 'asking' | 'finished' | null;
  /** The question, in one line, while `turn` is `asking`. */
  ask: string | null;
  /** GitHub pull requests the agent opened, oldest first. */
  pull_requests: ProjectPullRequest[];
  /** Where it stands, in one line from the helper model (intelligent interface). */
  summary?: string | null;
  automation_id: string | null;
  parent_conversation_id: string | null;
  created_at: string;
  updated_at: string;
}

export interface ProjectPullRequest {
  owner: string;
  repo: string;
  number: number;
}

export interface ProjectConversationsResponse {
  project_id: string;
  coordinator: ProjectConversation | null;
  conversations: ProjectConversation[];
}

/** Usage summed over some ledgers; amounts in different currencies are never added. */
export interface ProjectSpend {
  /** The model, on a per-model entry. */
  model_name: string | null;
  /** The cost when it is in one currency (`currency`); `null` when it mixes currencies. */
  cost: number | null;
  /** ISO 4217 code of `cost`; `null` with `cost`. */
  currency: string | null;
  /** The cost per ISO 4217 currency code. */
  cost_by_currency: Record<string, number>;
  /** `false` when some tokens came with no cost (a model without a known price). */
  priced: boolean;
  accumulated_token_usage: MetricsSnapshot['accumulated_token_usage'];
}

/** One member conversation's LLM usage, all its models together. */
export interface ProjectConversationUsage {
  conversation_id: string;
  title: string | null;
  /** Whether this is the project's coordinator. */
  coordinator: boolean;
  /** `null` when the conversation's saved state can't be read. */
  usage: ProjectSpend | null;
}

/** What a project has cost. Resolved and archived members count. */
export interface ProjectUsage {
  project_id: string;
  /** Every member conversation's usage. */
  total: ProjectSpend;
  /** `false` when some member's usage couldn't be read; `total` leaves those out. */
  complete: boolean;
  /** The total by model, costliest first. */
  models: ProjectSpend[];
  /** The coordinator first, then the others, costliest first. */
  conversations: ProjectConversationUsage[];
}

/** A coordinator conversation the server starts together with the project. */
export interface NewProjectCoordinator {
  working_dir: string;
  /** Unset, the user's active agent profile. */
  agent_profile_id?: string;
  title?: string;
  /** More tags; the server adds `project`. */
  tags?: Record<string, string>;
  /** The following are as in a conversation start request. */
  conversation_runtime?: StartConversationRequest['conversation_runtime'];
  agent_launch_additions?: StartConversationRequest['agent_launch_additions'];
  confirmation_policy?: StartConversationRequest['confirmation_policy'];
  security_analyzer?: StartConversationRequest['security_analyzer'];
  max_iterations?: number;
  /**
   * A conversation outside any project that the user starts this project from.
   * The coordinator runs at once on a note from the server (a user message with
   * sender `system`) naming it. Unset, the coordinator waits for the user.
   */
  source_conversation_id?: string;
}

export interface CreateProjectRequest {
  name: string;
  description?: string;
  /** Start the project's coordinator, a new conversation. */
  coordinator?: NewProjectCoordinator;
  worker_agent_profile_id?: string | null;
}

export type UpdateProjectRequest = Partial<Omit<CreateProjectRequest, 'coordinator'>>;

export interface ProjectTranscriptMessage {
  id: string;
  /** `user`, `agent` or `environment`. */
  source: string;
  sender: string | null;
  /** Cut at 4000 characters. */
  text: string;
  /** Whether it is the text of a `finish`. */
  finish: boolean;
  timestamp: string;
}

export interface ProjectTranscriptResponse {
  conversation_id: string;
  messages: ProjectTranscriptMessage[];
}

export interface ProjectArtifact {
  name: string;
  size: number;
  /** `user` for an upload, `agent` for a file a conversation saved. */
  source: 'user' | 'agent';
  conversation_id: string | null;
  created_at: string;
  updated_at: string;
}

export interface ProjectArtifactsResponse {
  artifacts: ProjectArtifact[];
}

export interface SaveConversationArtifactRequest {
  /** A member of the project. */
  conversation_id: string;
  /** A file inside that conversation's working directory. */
  path: string;
  /** Name in the project. Unset, the file's own name. */
  name?: string;
}

export interface ProjectMemoryFile {
  name: string;
  size: number;
  /** Pass it back to replace or delete the file. */
  revision: string;
  updated_at: string;
}

export interface ProjectMemoryFileContent extends ProjectMemoryFile {
  content: string;
}

export interface ProjectMemoryResponse {
  /** `MEMORY.md` first, then topic files. */
  files: ProjectMemoryFile[];
}

export interface ProjectDeleteResponse {
  deleted: boolean;
}

/** Ids compare without dashes or case: the `project` tag stores the plain hex form. */
export const projectIdKey = (id: string): string => id.replace(/-/g, '').toLowerCase();

export class ProjectsClient {
  public readonly host: string;
  public readonly apiKey?: string;
  private readonly client: HttpClient;

  constructor(options: ProjectsClientOptions) {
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

  async listProjects(callOptions?: CallOptions): Promise<Project[]> {
    const response = await this.client.get<ProjectsListResponse>('/api/projects', callOptions);
    return response.data.projects ?? [];
  }

  /**
   * Every project's counts in one request, oldest project first: for a list
   * of projects, instead of reading each project's conversations.
   */
  async listSummaries(callOptions?: CallOptions): Promise<ProjectSummary[]> {
    const response = await this.client.get<ProjectSummariesResponse>(
      '/api/projects/summaries',
      callOptions
    );
    return response.data.summaries ?? [];
  }

  /**
   * Create a project. With `coordinator`, the server also starts its
   * coordinator conversation, idle, and returns the project with
   * `coordinator_conversation_id` set; if it cannot start, no project is kept
   * and the request answers 422.
   */
  async createProject(request: CreateProjectRequest, callOptions?: CallOptions): Promise<Project> {
    const response = await this.client.post<Project>('/api/projects', request, callOptions);
    return response.data;
  }

  async getProject(projectId: string, callOptions?: CallOptions): Promise<Project> {
    const response = await this.client.get<Project>(projectPath(projectId), callOptions);
    return response.data;
  }

  async updateProject(
    projectId: string,
    request: UpdateProjectRequest,
    callOptions?: CallOptions
  ): Promise<Project> {
    const response = await this.client.patch<Project>(projectPath(projectId), request, callOptions);
    return response.data;
  }

  /** Delete a project with its artifacts and memory. Its conversations are kept. */
  async deleteProject(
    projectId: string,
    callOptions?: CallOptions
  ): Promise<ProjectDeleteResponse> {
    const response = await this.client.delete<ProjectDeleteResponse>(
      projectPath(projectId),
      callOptions
    );
    return response.data;
  }

  /** The project's conversations with what each needs from the user. */
  async listConversations(
    projectId: string,
    callOptions?: CallOptions
  ): Promise<ProjectConversationsResponse> {
    const response = await this.client.get<ProjectConversationsResponse>(
      projectPath(projectId, '/conversations'),
      callOptions
    );
    return {
      project_id: response.data.project_id ?? projectId,
      coordinator: response.data.coordinator ?? null,
      conversations: response.data.conversations ?? [],
    };
  }

  /** What the project has cost: every member's LLM usage, summed, with a row each. */
  async getUsage(projectId: string, callOptions?: CallOptions): Promise<ProjectUsage> {
    const response = await this.client.get<ProjectUsage>(
      projectPath(projectId, '/usage'),
      callOptions
    );
    return response.data;
  }

  /** Take a conversation out of the project. The coordinator cannot leave (409). */
  async removeConversation(
    projectId: string,
    conversationId: string,
    callOptions?: CallOptions
  ): Promise<ProjectDeleteResponse> {
    const response = await this.client.delete<ProjectDeleteResponse>(
      conversationPath(projectId, conversationId),
      callOptions
    );
    return response.data;
  }

  /**
   * Resolve a member conversation for the user (`resolved=user`). Idempotent.
   * Use this rather than a tag PATCH: the server owns the board tags.
   */
  async resolveConversation(
    projectId: string,
    conversationId: string,
    callOptions?: CallOptions
  ): Promise<void> {
    await this.client.post(
      conversationPath(projectId, conversationId, '/resolve'),
      undefined,
      callOptions
    );
  }

  /** Reopen a resolved member conversation. Idempotent. */
  async reopenConversation(
    projectId: string,
    conversationId: string,
    callOptions?: CallOptions
  ): Promise<void> {
    await this.client.post(
      conversationPath(projectId, conversationId, '/reopen'),
      undefined,
      callOptions
    );
  }

  /** A member's latest messages and `finish` texts, oldest first. */
  async readConversation(
    projectId: string,
    conversationId: string,
    options: { limit?: number } = {},
    callOptions?: CallOptions
  ): Promise<ProjectTranscriptResponse> {
    const response = await this.client.get<ProjectTranscriptResponse>(
      conversationPath(projectId, conversationId, '/messages'),
      {
        ...(options.limit === undefined ? undefined : { params: { limit: options.limit } }),
        ...callOptions,
      }
    );
    return response.data;
  }

  async listArtifacts(projectId: string, callOptions?: CallOptions): Promise<ProjectArtifact[]> {
    const response = await this.client.get<ProjectArtifactsResponse>(
      artifactPath(projectId),
      callOptions
    );
    return response.data.artifacts ?? [];
  }

  /** Upload a file to the project. Too large a file is a 413. */
  async uploadArtifact(
    projectId: string,
    file: Blob,
    options: { name?: string } = {},
    callOptions?: CallOptions
  ): Promise<ProjectArtifact> {
    const body = new FormData();
    const fileName = options.name ?? (file instanceof File ? file.name : 'upload');
    body.append('file', file, fileName);
    if (options.name !== undefined) body.append('name', options.name);
    const response = await this.client.post<ProjectArtifact>(
      artifactPath(projectId),
      body,
      callOptions
    );
    return response.data;
  }

  /** Copy a file from a member conversation's workspace into the project. */
  async saveConversationArtifact(
    projectId: string,
    request: SaveConversationArtifactRequest,
    callOptions?: CallOptions
  ): Promise<ProjectArtifact> {
    const response = await this.client.post<ProjectArtifact>(
      projectPath(projectId, '/artifacts/from-conversation'),
      request,
      callOptions
    );
    return response.data;
  }

  /** Download an artifact. The server always sends it as an attachment. */
  async downloadArtifact(
    projectId: string,
    name: string,
    callOptions?: CallOptions
  ): Promise<Blob> {
    const response = await this.client.get<Blob>(artifactPath(projectId, name), {
      responseType: 'blob',
      ...callOptions,
    });
    return response.data;
  }

  /** An artifact's contents as text, for a preview. */
  async readArtifactText(
    projectId: string,
    name: string,
    callOptions?: CallOptions
  ): Promise<string> {
    const response = await this.client.get<string>(artifactPath(projectId, name), {
      responseType: 'text',
      ...callOptions,
    });
    return response.data;
  }

  async deleteArtifact(
    projectId: string,
    name: string,
    callOptions?: CallOptions
  ): Promise<ProjectDeleteResponse> {
    const response = await this.client.delete<ProjectDeleteResponse>(
      artifactPath(projectId, name),
      callOptions
    );
    return response.data;
  }

  async listMemory(projectId: string, callOptions?: CallOptions): Promise<ProjectMemoryFile[]> {
    const response = await this.client.get<ProjectMemoryResponse>(
      memoryPath(projectId),
      callOptions
    );
    return response.data.files ?? [];
  }

  async readMemory(
    projectId: string,
    name: string,
    callOptions?: CallOptions
  ): Promise<ProjectMemoryFileContent> {
    const response = await this.client.get<ProjectMemoryFileContent>(
      memoryPath(projectId, name),
      callOptions
    );
    return response.data;
  }

  /**
   * Write a whole memory file. Pass the `revision` you read as `baseRevision`;
   * leave it out to create a new file. A stale revision answers 409 with the
   * current file to merge.
   */
  async writeMemory(
    projectId: string,
    name: string,
    content: string,
    options: { baseRevision?: string | null } = {},
    callOptions?: CallOptions
  ): Promise<ProjectMemoryFileContent> {
    const response = await this.client.put<ProjectMemoryFileContent>(
      memoryPath(projectId, name),
      {
        content,
        base_revision: options.baseRevision ?? null,
      },
      callOptions
    );
    return response.data;
  }

  async deleteMemory(
    projectId: string,
    name: string,
    options: { baseRevision?: string } = {},
    callOptions?: CallOptions
  ): Promise<ProjectDeleteResponse> {
    const response = await this.client.delete<ProjectDeleteResponse>(memoryPath(projectId, name), {
      ...(options.baseRevision === undefined
        ? undefined
        : { params: { base_revision: options.baseRevision } }),
      ...callOptions,
    });
    return response.data;
  }

  close(): void {
    this.client.close();
  }
}

function projectPath(projectId: string, rest = ''): string {
  return `/api/projects/${encodeURIComponent(projectId)}${rest}`;
}

function conversationPath(projectId: string, conversationId: string, rest = ''): string {
  return projectPath(projectId, `/conversations/${encodeURIComponent(conversationId)}${rest}`);
}

function artifactPath(projectId: string, name?: string): string {
  return projectPath(
    projectId,
    `/artifacts${name === undefined ? '' : `/${encodeURIComponent(name)}`}`
  );
}

function memoryPath(projectId: string, name?: string): string {
  return projectPath(
    projectId,
    `/memory${name === undefined ? '' : `/${encodeURIComponent(name)}`}`
  );
}
