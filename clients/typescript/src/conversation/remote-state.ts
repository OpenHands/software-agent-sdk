/**
 * Remote conversation state management
 */

import { HttpClient, type CallOptions } from '../client/http-client';
import { RemoteEventsList } from '../events/remote-events-list';
import {
  ConversationID,
  Event,
  ConversationExecutionStatus,
  AgentExecutionStatus,
  ConfirmationPolicyBase,
  // ConversationStats, // Unused for now
  AgentBase,
  ConversationCallbackType,
} from '../types/base';
import { ConversationInfo } from '../models/conversation';

const FULL_STATE_KEY = 'full_state';

export interface ConversationStateUpdateEvent extends Event {
  kind: 'ConversationStateUpdateEvent';
  key: string;
  value: unknown;
}

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value);

export class RemoteState {
  private client: HttpClient;
  private conversationId: string;
  private _events: RemoteEventsList;
  private cachedState: ConversationInfo | null = null;
  private cachedAt = 0;
  private lock = new AsyncLock();

  /** Cache TTL in milliseconds. Cached state older than this triggers a re-fetch. */
  static CACHE_TTL_MS = 2000;

  constructor(client: HttpClient, conversationId: string) {
    this.client = client;
    this.conversationId = conversationId;
    this._events = new RemoteEventsList(client, conversationId);
  }

  private async getConversationInfo(callOptions?: CallOptions): Promise<ConversationInfo> {
    return await this.lock.acquire(async () => {
      // Return cached state if available and fresh. The cache can be populated
      // by state-update events that still carry the `full_state` wrapper, so
      // normalize on the way out here too — this is the single unwrap point.
      if (this.cachedState !== null && Date.now() - this.cachedAt < RemoteState.CACHE_TTL_MS) {
        return this.normalizeFullState(this.cachedState);
      }

      // Fetch from REST API and normalize the `full_state` wrapper once.
      const response = await this.client.get<ConversationInfo>(
        `/api/conversations/${this.conversationId}`,
        callOptions
      );
      const conversationInfo = this.normalizeFullState(response.data);

      this.cachedState = conversationInfo;
      this.cachedAt = Date.now();
      return conversationInfo;
    });
  }

  /**
   * Unwrap the API's `full_state` wrapper so every accessor receives a flat
   * ConversationInfo. Centralizing this here means accessors never have to
   * unwrap themselves.
   */
  private normalizeFullState(info: ConversationInfo): ConversationInfo {
    const wrapped = info as ConversationInfo & { full_state?: ConversationInfo };
    return wrapped.full_state ?? info;
  }

  /**
   * Force a fresh fetch from the server, ignoring the cache.
   */
  async refresh(callOptions?: CallOptions): Promise<ConversationInfo> {
    this.cachedState = null;
    return this.getConversationInfo(callOptions);
  }

  async updateStateFromEvent(event: ConversationStateUpdateEvent): Promise<void> {
    await this.lock.acquire(async () => {
      // Handle full state snapshot
      if (event.key === FULL_STATE_KEY || event.key === '__full_state__') {
        if (this.cachedState === null) {
          this.cachedState = {} as ConversationInfo;
        }
        const stateValue =
          isRecord(event.value) && isRecord(event.value.full_state)
            ? event.value.full_state
            : event.value;
        if (!isRecord(stateValue)) {
          throw new Error('Full conversation state update must contain an object value.');
        }
        Object.assign(this.cachedState, stateValue);
      } else {
        if (this.cachedState === null) {
          this.cachedState = {} as ConversationInfo;
        }
        (this.cachedState as Record<string, unknown>)[event.key] = event.value;
      }
      this.cachedAt = Date.now();
    });
  }

  createStateUpdateCallback(onError?: (error: Error) => void): ConversationCallbackType {
    return (event: Event) => {
      if (event.kind === 'ConversationStateUpdateEvent') {
        this.updateStateFromEvent(event as ConversationStateUpdateEvent).catch((error) => {
          if (onError) {
            onError(
              error instanceof Error
                ? error
                : new Error(`Error updating state from event: ${error}`)
            );
          }
        });
      }
    };
  }

  get events(): RemoteEventsList {
    return this._events;
  }

  get id(): ConversationID {
    return this.conversationId;
  }

  /**
   * Get the current execution status of the conversation.
   * This method handles both the new `execution_status` field and the legacy `agent_status` field.
   */
  async getExecutionStatus(callOptions?: CallOptions): Promise<ConversationExecutionStatus> {
    const info = await this.getConversationInfo(callOptions);
    // Try new field first, fall back to legacy field
    const statusStr = info.execution_status ?? info.agent_status;
    if (statusStr === undefined || statusStr === null) {
      throw new Error(`execution_status missing in conversation info: ${JSON.stringify(info)}`);
    }
    return statusStr;
  }

  /**
   * @deprecated Use getExecutionStatus() instead. This method is kept for backward compatibility.
   */
  async getAgentStatus(callOptions?: CallOptions): Promise<AgentExecutionStatus> {
    return this.getExecutionStatus(callOptions);
  }

  async setAgentStatus(value: AgentExecutionStatus): Promise<void> {
    throw new Error(
      `Setting execution_status on RemoteState has no effect. ` +
        `Remote execution status is managed server-side. Attempted to set: ${value}`
    );
  }

  async getConfirmationPolicy(callOptions?: CallOptions): Promise<ConfirmationPolicyBase> {
    const info = await this.getConversationInfo(callOptions);
    const policyData = info.confirmation_policy;
    if (policyData === undefined || policyData === null) {
      throw new Error(`confirmation_policy missing in conversation info: ${JSON.stringify(info)}`);
    }
    return policyData;
  }

  async getActivatedKnowledgeSkills(callOptions?: CallOptions): Promise<string[]> {
    const info = await this.getConversationInfo(callOptions);
    return info.activated_knowledge_skills || [];
  }

  async getAgent(callOptions?: CallOptions): Promise<AgentBase> {
    const info = await this.getConversationInfo(callOptions);
    const agentData = info.agent;
    if (agentData === undefined || agentData === null) {
      throw new Error(`agent missing in conversation info: ${JSON.stringify(info)}`);
    }
    return agentData;
  }

  async getWorkspace(callOptions?: CallOptions): Promise<ConversationInfo['workspace']> {
    const info = await this.getConversationInfo(callOptions);
    const workspace = info.workspace;
    if (workspace === undefined || workspace === null) {
      throw new Error(`workspace missing in conversation info: ${JSON.stringify(info)}`);
    }
    return workspace;
  }

  async getPersistenceDir(callOptions?: CallOptions): Promise<string> {
    const info = await this.getConversationInfo(callOptions);
    const persistenceDir = info.persistence_dir;
    if (persistenceDir === undefined || persistenceDir === null) {
      throw new Error(`persistence_dir missing in conversation info: ${JSON.stringify(info)}`);
    }
    return persistenceDir;
  }

  async modelDump(callOptions?: CallOptions): Promise<Record<string, unknown>> {
    const info = await this.getConversationInfo(callOptions);
    return info;
  }

  async modelDumpJson(callOptions?: CallOptions): Promise<string> {
    const data = await this.modelDump(callOptions);
    return JSON.stringify(data);
  }
}

// Simple async lock for serializing state access
class AsyncLock {
  private locked = false;
  private queue: Array<() => void> = [];

  async acquire<T>(fn: () => Promise<T> | T): Promise<T> {
    return new Promise((resolve, reject) => {
      const execute = async () => {
        try {
          const result = await fn();
          resolve(result);
        } catch (error) {
          reject(error);
        } finally {
          const next = this.queue.shift();
          if (next) {
            next();
          } else {
            this.locked = false;
          }
        }
      };

      if (this.locked) {
        this.queue.push(execute);
      } else {
        this.locked = true;
        execute();
      }
    });
  }
}
