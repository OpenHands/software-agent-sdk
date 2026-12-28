/**
 * HTTP client for OpenHands Agent Server API
 */

import type { ValidationError as AgentServerValidationError } from '../generated/agent-server-schema';
import { credentialHeaders, resolveCredential } from './credentials';
import type { CredentialOptions } from './credentials';

/**
 * A `fetch` implementation the client sends its HTTP requests through, such as
 * a host's guarded or instrumented transport. It must accept the URL as a
 * string and honor `init.signal`. WebSocket connections do not use it.
 */
export type FetchLike = (url: string, init: RequestInit) => Promise<Response>;

export interface TransportOptions {
  /** Sends every HTTP request. Defaults to the global `fetch`. */
  fetch?: FetchLike;
}

export interface HttpClientOptions extends CredentialOptions, TransportOptions {
  baseUrl: string;
  timeout?: number;
}

/**
 * Per-call request options accepted by every public client method that talks
 * to the server.
 */
export interface CallOptions {
  /**
   * Cancels the call. A cancelled call rejects with the abort error as raised
   * (normally the signal's reason), never with a timeout error.
   */
  signal?: AbortSignal;
  /** Milliseconds before the call fails with a timeout. Overrides the client timeout. */
  timeout?: number;
}

export type ResponseType = 'auto' | 'json' | 'text' | 'blob' | 'arrayBuffer';

export interface RequestOptions {
  method: 'GET' | 'POST' | 'PUT' | 'DELETE' | 'PATCH';
  url: string;
  params?: Record<string, unknown>;
  data?: unknown;
  headers?: Record<string, string>;
  timeout?: number;
  acceptableStatusCodes?: Set<number>;
  responseType?: ResponseType;
  cache?: RequestCache;
  /**
   * Credentials mode for `fetch`. Use `'include'` for endpoints that issue or
   * consume cookies (e.g. the workspace-session cookie minted by
   * `POST /api/auth/workspace-session`) so the browser persists them across
   * origins.
   */
  credentials?: RequestCredentials;
  /**
   * Caller-owned cancellation signal, combined with the client timeout so a
   * request aborts on whichever fires first. Pass the lifecycle signal of the
   * component that owns the request (e.g. a React mount/`AbortController`) so
   * teardown or a retry cancels the in-flight call instead of leaving it to
   * resolve into a stale consumer.
   */
  signal?: AbortSignal;
}

export interface HttpResponse<T = unknown> {
  data: T;
  status: number;
  statusText: string;
  headers: Record<string, string>;
}

/**
 * One entry of an Agent Server validation error body:
 * `{"detail": [{"loc": [...], "msg": "...", "type": "..."}]}`. FastAPI request
 * validation answers 422 with this shape, and a few handlers reuse it.
 */
export type HttpValidationErrorItem = Pick<AgentServerValidationError, 'loc' | 'msg' | 'type'>;

/**
 * Marks HttpError instances. `Symbol.for` returns the same symbol in every
 * copy of this package, so {@link isHttpError} recognizes an error thrown by
 * another bundled copy, where `instanceof HttpError` is false. Copies built
 * before this brand existed do not set it.
 */
const HTTP_ERROR_BRAND = Symbol.for('@openhands/typescript-client/HttpError');

/**
 * Thrown when the server answers with a status the request does not accept.
 *
 * `message` is the transport text (`HTTP request failed (<status> <text>):
 * <body>`), meant for logs. Use {@link HttpError.detail} for the server's own
 * message, and {@link isHttpError} instead of `instanceof` when more than one
 * copy of this package may be loaded.
 */
export class HttpError extends Error {
  constructor(
    public status: number,
    public statusText: string,
    public response?: unknown,
    message?: string,
    /** Response headers, with lower-case names. */
    public headers: Record<string, string> = {}
  ) {
    super(message || `HTTP ${status}: ${statusText}`);
    this.name = 'HttpError';
    Object.defineProperty(this, HTTP_ERROR_BRAND, { value: true });
  }

  /**
   * How long the server asked the caller to wait, from the `Retry-After`
   * header (delay seconds or an HTTP date), in milliseconds. `undefined` when
   * the header is missing or unreadable; a date in the past gives `0`.
   */
  get retryAfterMs(): number | undefined {
    return parseRetryAfter(this.headers['retry-after']);
  }

  /**
   * The server's readable message from the parsed error body, or `undefined`
   * when the body carries none. Reads the Agent Server's error shapes:
   *
   * - `{"detail": "<message>"}`: returned as is.
   * - `{"detail": [{"loc", "msg", "type"}, ...]}` (validation errors): one
   *   entry gives its `msg`. Several entries are joined with `"; "`, and each
   *   `msg` is prefixed with its field name (the last string in `loc`) so the
   *   messages can be told apart, e.g. `"name: Field required; model: Field
   *   required"`. Use {@link HttpError.validationErrors} for the full `loc`.
   * - `{"detail": {"message": "<message>", ...}}` (e.g. a launch error with a
   *   `code`): the `message`.
   *
   * Any other body, including a non-JSON body (such as an HTML page from a
   * proxy) or a blank message, gives `undefined`; `response` still holds it.
   */
  get detail(): string | undefined {
    const body = this.response;
    if (!isRecord(body)) return undefined;
    const { detail } = body;
    if (typeof detail === 'string') return nonBlank(detail);
    if (Array.isArray(detail)) return formatValidationErrors(this.validationErrors);
    if (isRecord(detail) && typeof detail.message === 'string') return nonBlank(detail.message);
    return undefined;
  }

  /**
   * The entries of a validation error body (`{"detail": [{"loc", "msg",
   * "type"}, ...]}`), or `undefined` when the body is not one. Each entry is
   * copied with only `loc`, `msg` and `type`; an entry is skipped unless `loc`
   * is an array of strings and numbers and `msg` and `type` are strings.
   */
  get validationErrors(): HttpValidationErrorItem[] | undefined {
    const body = this.response;
    if (!isRecord(body) || !Array.isArray(body.detail)) return undefined;
    const items = body.detail
      .filter(isValidationErrorItem)
      .map(({ loc, msg, type }) => ({ loc: [...loc], msg, type }));
    return items.length > 0 ? items : undefined;
  }
}

const RUN_NOT_STARTED_BRAND = Symbol.for('@openhands/typescript-client/RunNotStartedError');

/**
 * The server saved the input (a message or an `ask_user` answer) but did not
 * start the run, because its run capacity is full (HTTP 429). Do not send the
 * input again, or the agent gets it twice: start the run with
 * `runConversation` (`POST /run`) later, after {@link HttpError.retryAfterMs}
 * when the server gives it.
 */
export class RunNotStartedError extends HttpError {
  constructor(error: HttpError) {
    super(error.status, error.statusText, error.response, error.message, error.headers);
    this.name = 'RunNotStartedError';
    this.cause = error;
    Object.defineProperty(this, RUN_NOT_STARTED_BRAND, { value: true });
  }
}

/**
 * Whether `value` is a {@link RunNotStartedError}, including one created by
 * another copy of this package.
 */
export function isRunNotStartedError(value: unknown): value is RunNotStartedError {
  return (
    value instanceof RunNotStartedError ||
    (isHttpError(value) &&
      (value as unknown as Record<symbol, unknown>)[RUN_NOT_STARTED_BRAND] === true)
  );
}

/**
 * Whether `value` is an {@link HttpError}, including one created by another
 * copy of this package (for example when an app and a library each bundle
 * their own), where `instanceof HttpError` is false. The other copy must be
 * a version that brands its errors, i.e. this one or later.
 */
export function isHttpError(value: unknown): value is HttpError {
  return (
    value instanceof HttpError ||
    (typeof value === 'object' &&
      value !== null &&
      (value as Record<symbol, unknown>)[HTTP_ERROR_BRAND] === true)
  );
}

function parseRetryAfter(value: string | undefined): number | undefined {
  const text = value?.trim();
  if (!text) return undefined;
  if (/^\d+$/.test(text)) return Number(text) * 1000;
  const date = /GMT$/i.test(text) ? Date.parse(text) : NaN;
  if (Number.isNaN(date)) return undefined;
  return Math.max(0, date - Date.now());
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function nonBlank(text: string): string | undefined {
  return text.trim() ? text : undefined;
}

function isValidationErrorItem(value: unknown): value is HttpValidationErrorItem {
  if (!isRecord(value)) return false;
  const { loc, msg, type } = value;
  return (
    typeof msg === 'string' &&
    typeof type === 'string' &&
    Array.isArray(loc) &&
    loc.every((part) => typeof part === 'string' || typeof part === 'number')
  );
}

function formatValidationErrors(items: HttpValidationErrorItem[] | undefined): string | undefined {
  const withMessage = (items ?? []).filter(({ msg }) => msg.trim());
  if (withMessage.length === 0) return undefined;
  if (withMessage.length === 1) return withMessage[0].msg;
  return withMessage
    .map(({ loc, msg }) => {
      const field = fieldName(loc);
      return field ? `${field}: ${msg}` : msg;
    })
    .join('; ');
}

/** The last non-empty string in a validation `loc`, e.g. `name` in `['body', 'name']`. */
function fieldName(loc: HttpValidationErrorItem['loc']): string | undefined {
  for (let index = loc.length - 1; index >= 0; index -= 1) {
    const part = loc[index];
    if (typeof part === 'string' && part !== '') return part;
  }
  return undefined;
}

export class HttpClient {
  private baseUrl: string;
  private credentials: CredentialOptions;
  private timeout: number;
  private readonly fetchImpl?: FetchLike;

  constructor(options: HttpClientOptions) {
    this.baseUrl = options.baseUrl.replace(/\/$/, '');
    this.credentials = {
      apiKey: options.apiKey,
      apiKeyProvider: options.apiKeyProvider,
      authScheme: options.authScheme,
    };
    this.timeout = options.timeout || 60000;
    this.fetchImpl = options.fetch;
  }

  private send(url: string, init: RequestInit): Promise<Response> {
    return this.fetchImpl ? this.fetchImpl(url, init) : fetch(url, init);
  }

  /**
   * The provider is called per request so its refreshed credential is always
   * used. A static key is read synchronously, keeping `fetch` on the same tick.
   */
  private credentialHeaders(): Record<string, string> | Promise<Record<string, string>> {
    const { apiKey, apiKeyProvider, authScheme } = this.credentials;
    if (!apiKeyProvider) return credentialHeaders(apiKey, authScheme);
    return resolveCredential(this.credentials).then((credential) =>
      credentialHeaders(credential, authScheme)
    );
  }

  private buildUrl(path: string, params?: Record<string, unknown>): URL {
    const relativePath = path.startsWith('/') ? path.slice(1) : path;
    const url = new URL(relativePath, this.baseUrl + '/');

    if (params) {
      Object.entries(params).forEach(([key, value]) => {
        if (value !== undefined && value !== null) {
          if (Array.isArray(value)) {
            value.forEach((item) => url.searchParams.append(key, String(item)));
          } else {
            url.searchParams.append(key, String(value));
          }
        }
      });
    }

    return url;
  }

  async request<T = unknown>(options: RequestOptions): Promise<HttpResponse<T>> {
    // `fetch` (and browsers) reject a body on a GET request, but a few
    // agent-server batch endpoints (e.g. `GET /api/bash/bash_events/` and
    // `GET /api/conversations/{id}/events`) are declared as GET-with-required-body.
    // Route those through Node's http(s) module, which permits a GET body, and
    // leave the fetch path untouched for every other request.
    if (options.method === 'GET' && options.data !== undefined && options.data !== null) {
      return this.requestWithBodyOnGet<T>(options);
    }

    const url = this.buildUrl(options.url, options.params);

    const headers: Record<string, string> = {
      'Content-Type': 'application/json',
      ...options.headers,
    };

    const auth = this.credentialHeaders();
    Object.assign(headers, auth instanceof Promise ? await auth : auth);

    const requestInit: RequestInit = {
      method: options.method,
      headers,
      signal: combineAbortSignals(
        options.signal,
        AbortSignal.timeout(options.timeout || this.timeout)
      ),
    };

    if (options.credentials) {
      requestInit.credentials = options.credentials;
    }

    if (options.cache) {
      requestInit.cache = options.cache;
    }

    if (options.data && options.method !== 'GET') {
      if (options.data instanceof FormData) {
        delete headers['Content-Type'];
        requestInit.body = options.data;
      } else {
        requestInit.body = JSON.stringify(options.data);
      }
    }

    try {
      const response = await this.send(url.toString(), requestInit);

      const isAcceptable =
        options.acceptableStatusCodes?.has(response.status) ||
        (!options.acceptableStatusCodes && response.ok);

      if (!isAcceptable) {
        let errorContent: unknown;
        try {
          const contentType = response.headers.get('content-type');
          if (contentType?.includes('application/json')) {
            errorContent = await response.json();
          } else {
            errorContent = await response.text();
          }
        } catch {
          errorContent = null;
        }

        throw new HttpError(
          response.status,
          response.statusText,
          errorContent,
          `HTTP request failed (${response.status} ${response.statusText}): ${JSON.stringify(errorContent)}`,
          headersOf(response)
        );
      }

      const data = (await this.parseResponse<T>(response, options.responseType || 'auto')) as T;
      const responseHeaders = headersOf(response);

      return {
        data,
        status: response.status,
        statusText: response.statusText,
        headers: responseHeaders,
      };
    } catch (error) {
      // A caller-owned signal that already fired means the request was
      // cancelled by its owner, not that the client timeout elapsed.
      if (error instanceof HttpError || options.signal?.aborted) {
        throw error;
      }

      if (error instanceof Error) {
        if (error.name === 'AbortError' || error.name === 'TimeoutError') {
          throw new Error(`Request timeout after ${options.timeout || this.timeout}ms`, {
            cause: error,
          });
        }
        throw new Error(`Request failed: ${error.message}`, { cause: error });
      }

      throw new Error('Unknown request error', { cause: error });
    }
  }

  /**
   * Issue a GET request that carries a JSON body via Node's `http`/`https`
   * module. `fetch` throws `TypeError: Request with GET/HEAD method cannot have
   * body`, so this is the only way to call the agent-server's GET-with-body
   * batch endpoints. Mirrors the URL/header/error/parse behavior of the fetch
   * path in {@link request}. Node-only by nature (browsers forbid GET bodies).
   * Refused when a custom `fetch` is set, so the request never leaves through
   * another transport than the one the host chose.
   */
  private async requestWithBodyOnGet<T = unknown>(
    options: RequestOptions
  ): Promise<HttpResponse<T>> {
    if (this.fetchImpl) {
      throw new Error(
        `${options.url} needs a GET request with a body, which a custom fetch cannot send`
      );
    }
    options.signal?.throwIfAborted();
    const url = this.buildUrl(options.url, options.params);

    const body = typeof options.data === 'string' ? options.data : JSON.stringify(options.data);

    const headers: Record<string, string> = {
      'Content-Type': 'application/json',
      ...options.headers,
      'Content-Length': String(Buffer.byteLength(body)),
    };

    const auth = this.credentialHeaders();
    Object.assign(headers, auth instanceof Promise ? await auth : auth);

    const transport =
      url.protocol === 'https:' ? await import('node:https') : await import('node:http');
    const timeoutMs = options.timeout || this.timeout;
    // The awaits above yield, so the caller may have aborted since the check
    // on entry; an abort listener added to an aborted signal never fires.
    options.signal?.throwIfAborted();

    return new Promise<HttpResponse<T>>((resolve, reject) => {
      const req = transport.request(url, { method: options.method, headers }, (res) => {
        const chunks: Buffer[] = [];
        res.on('error', (error: Error) => {
          reject(new Error(`Request failed: ${error.message}`, { cause: error }));
        });
        res.on('data', (chunk: Buffer) => chunks.push(chunk));
        res.on('end', () => {
          try {
            const status = res.statusCode ?? 0;
            const statusText = res.statusMessage ?? '';
            const responseHeaders: Record<string, string> = {};
            for (const [key, value] of Object.entries(res.headers)) {
              if (value !== undefined) {
                responseHeaders[key] = Array.isArray(value) ? value.join(', ') : value;
              }
            }

            const buffer = Buffer.concat(chunks);
            const contentType = responseHeaders['content-type'];

            const isAcceptable =
              options.acceptableStatusCodes?.has(status) ||
              (!options.acceptableStatusCodes && status >= 200 && status < 300);

            if (!isAcceptable) {
              const text = buffer.toString('utf-8');
              let errorContent: unknown;
              try {
                errorContent = contentType?.includes('application/json') ? JSON.parse(text) : text;
              } catch {
                errorContent = text || null;
              }

              reject(
                new HttpError(
                  status,
                  statusText,
                  errorContent,
                  `HTTP request failed (${status} ${statusText}): ${JSON.stringify(errorContent)}`,
                  responseHeaders
                )
              );
              return;
            }

            const data = this.parseNodeResponse<T>(
              buffer,
              contentType,
              options.responseType || 'auto'
            );

            resolve({ data, status, statusText, headers: responseHeaders });
          } catch (error) {
            reject(error);
          }
        });
      });

      req.on('error', (error: Error) => {
        if (options.signal?.aborted) {
          reject(options.signal.reason);
          return;
        }
        reject(new Error(`Request failed: ${error.message}`, { cause: error }));
      });

      req.setTimeout(timeoutMs, () => {
        req.destroy(new Error(`Request timeout after ${timeoutMs}ms`));
      });

      const signal = options.signal;
      if (signal) {
        const onAbort = () => req.destroy();
        signal.addEventListener('abort', onAbort, { once: true });
        req.on('close', () => signal.removeEventListener('abort', onAbort));
      }

      req.end(body);
    });
  }

  private parseNodeResponse<T>(
    buffer: Buffer,
    contentType: string | undefined,
    responseType: ResponseType
  ): T {
    if (responseType === 'blob') {
      return new Blob([new Uint8Array(buffer)]) as T;
    }

    if (responseType === 'arrayBuffer') {
      return buffer.buffer.slice(buffer.byteOffset, buffer.byteOffset + buffer.byteLength) as T;
    }

    const text = buffer.toString('utf-8');

    if (responseType === 'text') {
      return text as T;
    }

    if (responseType === 'json') {
      return (text ? JSON.parse(text) : undefined) as T;
    }

    if (contentType?.includes('application/json')) {
      return (text ? JSON.parse(text) : undefined) as T;
    }

    return text as T;
  }

  private async parseResponse<T>(response: Response, responseType: ResponseType): Promise<T> {
    if (responseType === 'json') {
      return (await response.json()) as T;
    }

    if (responseType === 'text') {
      return (await response.text()) as T;
    }

    if (responseType === 'blob') {
      return (await response.blob()) as T;
    }

    if (responseType === 'arrayBuffer') {
      return (await response.arrayBuffer()) as T;
    }

    const contentType = response.headers.get('content-type');
    if (contentType?.includes('application/json')) {
      return (await response.json()) as T;
    }
    return (await response.text()) as T;
  }

  async get<T = unknown>(
    url: string,
    options?: Omit<RequestOptions, 'method' | 'url'>
  ): Promise<HttpResponse<T>> {
    return this.request<T>({ method: 'GET', url, ...options });
  }

  async post<T = unknown>(
    url: string,
    data?: unknown,
    options?: Omit<RequestOptions, 'method' | 'url' | 'data'>
  ): Promise<HttpResponse<T>> {
    return this.request<T>({ method: 'POST', url, data, ...options });
  }

  async put<T = unknown>(
    url: string,
    data?: unknown,
    options?: Omit<RequestOptions, 'method' | 'url' | 'data'>
  ): Promise<HttpResponse<T>> {
    return this.request<T>({ method: 'PUT', url, data, ...options });
  }

  async patch<T = unknown>(
    url: string,
    data?: unknown,
    options?: Omit<RequestOptions, 'method' | 'url' | 'data'>
  ): Promise<HttpResponse<T>> {
    return this.request<T>({ method: 'PATCH', url, data, ...options });
  }

  async delete<T = unknown>(
    url: string,
    options?: Omit<RequestOptions, 'method' | 'url'>
  ): Promise<HttpResponse<T>> {
    return this.request<T>({ method: 'DELETE', url, ...options });
  }

  close(): void {
    // No cleanup needed for fetch-based client
  }
}

/**
 * Combine a caller-owned signal with the client timeout signal so the request
 * aborts on whichever fires first. Returns the timeout signal unchanged when no
 * caller signal is supplied, keeping the single-signal behavior identical.
 */
function headersOf(response: Response): Record<string, string> {
  const headers: Record<string, string> = {};
  response.headers.forEach((value, key) => {
    headers[key] = value;
  });
  return headers;
}

function combineAbortSignals(
  callerSignal: AbortSignal | undefined,
  timeoutSignal: AbortSignal
): AbortSignal {
  if (!callerSignal) {
    return timeoutSignal;
  }
  return AbortSignal.any([callerSignal, timeoutSignal]);
}
