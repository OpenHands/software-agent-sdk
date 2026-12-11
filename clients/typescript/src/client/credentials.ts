/**
 * Credentials for the Agent Server, static or refreshed on every use.
 */

/**
 * How a credential is presented. `session-api-key` sends `X-Session-API-Key`
 * (WebSocket auth frame field `session_api_key`); `bearer` sends
 * `Authorization: Bearer` (auth frame field `token`).
 */
export type AuthScheme = 'session-api-key' | 'bearer';

/**
 * Returns the credential to present right now (for example a fresh JWT). It is
 * called for every HTTP request and every WebSocket (re)connect, so it should
 * cache and refresh the token itself rather than mint a new one on each call.
 */
export type ApiKeyProvider = () => string | Promise<string>;

export interface CredentialOptions {
  /** Static credential. Ignored when `apiKeyProvider` is set. */
  apiKey?: string;
  /** Refreshable credential. Takes precedence over `apiKey`. */
  apiKeyProvider?: ApiKeyProvider;
  /** How the credential is sent. Defaults to `session-api-key`. */
  authScheme?: AuthScheme;
}

/** Thrown when the credential provider fails or returns no usable credential. */
export class CredentialRefreshError extends Error {
  constructor(message: string, cause?: Error) {
    super(message, cause ? { cause } : undefined);
    this.name = 'CredentialRefreshError';
  }
}

/** The credential to present now: the provider's when set, else `apiKey`. */
export async function resolveCredential(options: CredentialOptions): Promise<string | undefined> {
  if (!options.apiKeyProvider) return options.apiKey || undefined;
  let credential: unknown;
  try {
    credential = await options.apiKeyProvider();
  } catch (error) {
    const cause = error instanceof Error ? error : new Error(String(error));
    throw new CredentialRefreshError(
      `Could not obtain a credential from the provider: ${cause.message}`,
      cause
    );
  }
  if (typeof credential !== 'string' || !credential) {
    throw new CredentialRefreshError(
      'The credential provider returned an empty or non-string credential'
    );
  }
  return credential;
}

export function credentialHeaders(
  credential: string | undefined,
  scheme: AuthScheme = 'session-api-key'
): Record<string, string> {
  if (!credential) return {};
  return scheme === 'bearer'
    ? { Authorization: `Bearer ${credential}` }
    : { 'X-Session-API-Key': credential };
}

/** The first-frame auth message the Agent Server's WebSockets expect. */
export function webSocketAuthFrame(
  credential: string,
  scheme: AuthScheme = 'session-api-key'
): string {
  return JSON.stringify(
    scheme === 'bearer'
      ? { type: 'auth', token: credential }
      : { type: 'auth', session_api_key: credential }
  );
}
