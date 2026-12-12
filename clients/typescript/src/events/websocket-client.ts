/**
 * WebSocket client for real-time event streaming
 */

import { Event, ConversationCallbackType } from '../types/base';
import {
  ConversationEventStream,
  buildConversationEventStreamUrl,
} from '../client/conversation-event-stream';
import type { ApiKeyProvider, AuthScheme } from '../client/credentials';
import { WEBSOCKET_UNAVAILABLE_MESSAGE, getGlobalWebSocket } from './global-websocket';

/**
 * Error callback type for reporting non-fatal errors.
 * Library code calls this instead of console.error so callers can handle errors.
 */
export type ErrorCallbackType = (error: Error) => void;

export interface WebSocketClientOptions {
  host: string;
  conversationId: string;
  callback: ConversationCallbackType;
  apiKey?: string;
  /** Called on every (re)connect for the credential to present; overrides `apiKey`. */
  apiKeyProvider?: ApiKeyProvider;
  /** How the credential is sent in the auth frame. Defaults to `session-api-key`. */
  authScheme?: AuthScheme;
  /** Optional error callback. Called for non-fatal errors (parse failures, connection issues). */
  onError?: ErrorCallbackType;
}

/** Typed event adapter over the same transport used by browser consumers. */
export class WebSocketCallbackClient {
  private stream?: ConversationEventStream;

  constructor(private options: WebSocketClientOptions) {}

  private createStream(): ConversationEventStream {
    const options = this.options;
    let lastError: Error | null = null;
    return new ConversationEventStream({
      url: buildConversationEventStreamUrl(options.host, options.conversationId),
      sessionApiKey: options.apiKey,
      apiKeyProvider: options.apiKeyProvider,
      authScheme: options.authScheme,
      reconnect: { enabled: true },
      createWebSocket: (url) => {
        const WebSocketImpl = getGlobalWebSocket();
        if (!WebSocketImpl) throw new Error(WEBSOCKET_UNAVAILABLE_MESSAGE);
        return new WebSocketImpl(url);
      },
      onMessage: (event) => {
        try {
          const message = typeof event.data === 'string' ? event.data : event.data.toString();
          options.callback(JSON.parse(message) as Event);
        } catch (error) {
          options.onError?.(
            new Error(
              `Error processing WebSocket message: ${error instanceof Error ? error.message : String(error)}`
            )
          );
        }
      },
      onStateChange: ({ error }) => {
        if (error && error !== lastError) options.onError?.(error);
        lastError = error;
      },
    });
  }

  start(): void {
    try {
      this.stream ??= this.createStream();
      this.stream.start();
    } catch (error) {
      this.options.onError?.(error instanceof Error ? error : new Error(String(error)));
    }
  }

  stop(): void {
    this.stream?.stop();
  }
}
