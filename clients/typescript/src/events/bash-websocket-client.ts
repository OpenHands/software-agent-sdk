/**
 * WebSocket client for bash event streaming.
 */

import { BashEvent } from '../models/workspace';
import { ErrorCallbackType } from './websocket-client';
import { resolveCredential, webSocketAuthFrame } from '../client/credentials';
import type { ApiKeyProvider, AuthScheme } from '../client/credentials';
import { WEBSOCKET_UNAVAILABLE_MESSAGE, getGlobalWebSocket } from './global-websocket';

export interface BashWebSocketClientOptions {
  host: string;
  callback: (event: BashEvent) => void;
  apiKey?: string;
  /**
   * Called on every (re)connect for the credential to present, which is sent in
   * the first-frame auth message instead of the URL. Overrides `apiKey`.
   */
  apiKeyProvider?: ApiKeyProvider;
  /** How the credential is sent. `bearer` also uses the first-frame auth message. */
  authScheme?: AuthScheme;
  resendMode?: 'all';
  onError?: ErrorCallbackType;
}

export class BashWebSocketClient {
  private host: string;
  private callback: (event: BashEvent) => void;
  private apiKey?: string;
  private apiKeyProvider?: ApiKeyProvider;
  private authScheme?: AuthScheme;
  private resendMode?: 'all';
  private onError?: ErrorCallbackType;
  private ws?: any;
  private reconnectDelay = 1000;
  private maxReconnectDelay = 30000;
  private currentDelay = 1000;
  private shouldReconnect = true;
  private reconnectTimer?: NodeJS.Timeout;

  constructor(options: BashWebSocketClientOptions) {
    this.host = options.host;
    this.callback = options.callback;
    this.apiKey = options.apiKey;
    this.apiKeyProvider = options.apiKeyProvider;
    this.authScheme = options.authScheme;
    this.resendMode = options.resendMode;
    this.onError = options.onError;
  }

  start(): void {
    if (this.ws) {
      return;
    }

    this.shouldReconnect = true;
    this.connect();
  }

  stop(): void {
    this.shouldReconnect = false;

    if (this.reconnectTimer) {
      clearTimeout(this.reconnectTimer);
      this.reconnectTimer = undefined;
    }

    if (this.ws) {
      const socket = this.ws;
      this.ws = undefined;
      socket.onopen = socket.onclose = socket.onmessage = null;
      // ws emits an error when a CONNECTING socket is closed.
      socket.onerror = () => {};
      socket.close();
    }
  }

  private connect(): void {
    try {
      const WebSocketImpl = getGlobalWebSocket();
      if (!WebSocketImpl) throw new Error(WEBSOCKET_UNAVAILABLE_MESSAGE);
      const url = new URL(this.host);
      const wsScheme = url.protocol === 'https:' ? 'wss:' : 'ws:';
      const wsUrl = `${wsScheme}//${url.host}${url.pathname.replace(/\/$/, '')}/sockets/bash-events`;
      const query = new URLSearchParams();

      const firstFrameAuth = this.apiKeyProvider !== undefined || this.authScheme === 'bearer';
      if (this.apiKey && !firstFrameAuth) {
        query.set('session_api_key', this.apiKey);
      }

      if (this.resendMode) {
        query.set('resend_mode', this.resendMode);
      }

      const finalUrl = query.size > 0 ? `${wsUrl}?${query.toString()}` : wsUrl;
      const ws = new WebSocketImpl(finalUrl);
      this.ws = ws;

      ws.onopen = () => {
        this.currentDelay = this.reconnectDelay;
        if (firstFrameAuth) void this.authenticate(ws);
      };

      ws.onmessage = (event: { data: unknown }) => {
        try {
          const message = typeof event.data === 'string' ? event.data : String(event.data);
          const eventData: BashEvent = JSON.parse(message);
          this.callback(eventData);
        } catch (error) {
          this.reportError(
            new Error(
              `Error processing bash WebSocket message: ${error instanceof Error ? error.message : String(error)}`
            )
          );
        }
      };

      ws.onclose = () => {
        this.ws = undefined;
        if (this.shouldReconnect) {
          this.scheduleReconnect();
        }
      };

      ws.onerror = () => {
        if (this.shouldReconnect) {
          this.scheduleReconnect();
        }
      };
    } catch (error) {
      this.reportError(
        new Error(
          `Failed to create bash WebSocket connection: ${error instanceof Error ? error.message : String(error)}`
        )
      );
      if (this.shouldReconnect) {
        this.scheduleReconnect();
      }
    }
  }

  private async authenticate(ws: { send(data: string): void; close(): void }): Promise<void> {
    try {
      const credential = await resolveCredential({
        apiKey: this.apiKey,
        apiKeyProvider: this.apiKeyProvider,
      });
      if (this.ws !== ws) return;
      if (credential) ws.send(webSocketAuthFrame(credential, this.authScheme));
    } catch (error) {
      if (this.ws !== ws) return;
      this.reportError(error instanceof Error ? error : new Error(String(error)));
      ws.close();
    }
  }

  private reportError(error: Error): void {
    if (this.onError) {
      this.onError(error);
    }
  }

  private scheduleReconnect(): void {
    if (this.reconnectTimer) {
      return;
    }

    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = undefined;
      if (this.shouldReconnect) {
        this.connect();
        this.currentDelay = Math.min(this.currentDelay * 2, this.maxReconnectDelay);
      }
    }, this.currentDelay);
  }
}
