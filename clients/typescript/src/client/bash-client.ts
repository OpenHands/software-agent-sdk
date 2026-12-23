import { HttpError, type CallOptions } from './http-client';
import { createRuntimeHttpClients } from './runtime-transport';
import type { RuntimeServiceClientOptions } from './runtime-transport';
import type { HttpClient } from './http-client';
import {
  BashCommand,
  BashEvent,
  BashEventPage,
  BashEventSearchOptions,
  BashOutput,
  ClearBashEventsResponse,
  ExecuteBashRequest,
} from '../models/workspace';

export type BashClientOptions = RuntimeServiceClientOptions;

export class BashClient {
  public readonly host: string;
  public readonly apiKey?: string;
  private readonly client: HttpClient;

  constructor(options: BashClientOptions) {
    const { runtimeClient } = createRuntimeHttpClients(options);
    this.host = options.host.replace(/\/$/, '');
    this.apiKey = options.apiKey;
    this.client = runtimeClient;
  }

  async searchEvents(
    options: BashEventSearchOptions = {},
    callOptions?: CallOptions
  ): Promise<BashEventPage> {
    const response = await this.client.get<BashEventPage>('/api/bash/bash_events/search', {
      params: options as Record<string, unknown>,
      ...callOptions,
    });
    return response.data;
  }

  async getEvent(eventId: string, callOptions?: CallOptions): Promise<BashEvent> {
    const response = await this.client.get<BashEvent>(
      `/api/bash/bash_events/${eventId}`,
      callOptions
    );
    return response.data;
  }

  async getEvents(eventIds: string[], callOptions?: CallOptions): Promise<Array<BashEvent | null>> {
    return Promise.all(
      eventIds.map(async (eventId) => {
        try {
          return await this.getEvent(eventId, callOptions);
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
   * Batch-fetch bash events in a single request via `GET /api/bash/bash_events/`.
   *
   * Unlike {@link getEvents} (which fans out one request per id), this calls the
   * server-side batch endpoint and returns one entry per requested id, with
   * `null` in the slots of any missing event — preserving input order.
   */
  async batchGetEvents(
    eventIds: string[],
    callOptions?: CallOptions
  ): Promise<Array<BashEvent | null>> {
    const response = await this.client.get<(BashEvent | null)[]>('/api/bash/bash_events/', {
      data: eventIds,
      ...callOptions,
    });
    return response.data;
  }

  async startCommand(
    request: string | ExecuteBashRequest,
    cwd?: string,
    timeout?: number,
    callOptions?: CallOptions
  ): Promise<BashCommand> {
    const payload = this.normalizeRequest(request, cwd, timeout);
    const response = await this.client.post<BashCommand>(
      '/api/bash/start_bash_command',
      payload,
      callOptions
    );
    return response.data;
  }

  async executeCommand(
    request: string | ExecuteBashRequest,
    cwd?: string,
    timeout?: number,
    callOptions?: CallOptions
  ): Promise<BashOutput> {
    const payload = this.normalizeRequest(request, cwd, timeout);
    const response = await this.client.post<BashOutput>('/api/bash/execute_bash_command', payload, {
      timeout: ((payload.timeout || 30) + 10) * 1000,
      ...callOptions,
    });
    return response.data;
  }

  async clearEvents(callOptions?: CallOptions): Promise<ClearBashEventsResponse> {
    const response = await this.client.delete<ClearBashEventsResponse>(
      '/api/bash/bash_events',
      callOptions
    );
    return response.data;
  }

  /**
   * Stop a running bash command by id. Unknown or already-finished ids
   * resolve successfully, matching the server's idempotency contract.
   */
  async stopCommand(commandId: string, callOptions?: CallOptions): Promise<void> {
    try {
      await this.client.post(`/api/bash/bash_commands/${commandId}/stop`, {}, callOptions);
    } catch (error) {
      if (error instanceof HttpError && error.status === 404) {
        return;
      }
      throw error;
    }
  }

  close(): void {
    this.client.close();
  }

  private normalizeRequest(
    request: string | ExecuteBashRequest,
    cwd?: string,
    timeout?: number
  ): ExecuteBashRequest {
    if (typeof request === 'string') {
      return {
        command: request,
        ...(cwd ? { cwd } : {}),
        ...(timeout !== undefined ? { timeout: Math.floor(timeout) } : {}),
      };
    }

    return {
      ...request,
      ...(request.timeout !== undefined ? { timeout: Math.floor(request.timeout) } : {}),
    };
  }
}
