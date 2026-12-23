/**
 * Secret Registry for Conversations
 *
 * Manages secrets and injects them into commands when needed.
 * Provides secret masking in output to prevent accidental exposure.
 * This mirrors the Python SDK's SecretRegistry class.
 */

import { SecretValue } from '../types/base';

// Re-export so existing consumers of this module still find the type
export type { SecretValue } from '../types/base';

/**
 * Secret source types
 */
export type SecretSourceKind = 'static' | 'callable';

/**
 * Base interface for secret sources
 */
export interface SecretSource {
  kind: SecretSourceKind;
  getValue(): string | null;
}

/**
 * Static secret source - stores a fixed value
 */
export class StaticSecretSource implements SecretSource {
  readonly kind: SecretSourceKind = 'static';
  private value: string;

  constructor(value: string) {
    this.value = value;
  }

  getValue(): string {
    return this.value;
  }
}

/**
 * Callable secret source - evaluates a function to get the value
 */
export class CallableSecretSource implements SecretSource {
  readonly kind: SecretSourceKind = 'callable';
  private getter: () => string;

  constructor(getter: () => string) {
    this.getter = getter;
  }

  getValue(): string | null {
    try {
      return this.getter();
    } catch {
      return null;
    }
  }
}

/**
 * Wrap a SecretValue into a SecretSource
 */
function wrapSecret(value: SecretValue): SecretSource {
  if (typeof value === 'function') {
    return new CallableSecretSource(value);
  }
  return new StaticSecretSource(value);
}

/**
 * Manages secrets and injects them into bash commands when needed.
 *
 * The secret registry stores a mapping of secret keys to SecretSources
 * that retrieve the actual secret values. When a bash command is about to be
 * executed, it scans the command for any secret keys and provides the
 * corresponding environment variables.
 *
 * Additionally, it tracks the latest exported values to enable consistent masking
 * even when callable secrets fail on subsequent calls.
 *
 * Example:
 * ```typescript
 * const registry = new SecretRegistry();
 * registry.updateSecrets({
 *   'API_KEY': 'sk-secret-key',
 *   'DYNAMIC_TOKEN': () => getToken(),
 * });
 *
 * // Get env vars for a command
 * const envVars = registry.getSecretsAsEnvVars('curl -H "Authorization: Bearer $API_KEY" ...');
 *
 * // Mask secrets in output
 * const maskedOutput = registry.maskSecretsInOutput('Response with sk-secret-key visible');
 * // Returns: 'Response with <secret-hidden> visible'
 * ```
 */
export class SecretRegistry {
  /** Map of secret key to secret source */
  private secretSources: Map<string, SecretSource> = new Map();

  /**
   * Every value exported for each key, for masking. A shell keeps a value it
   * was given after the secret rotates, so earlier values stay masked.
   */
  private exportedValues: Map<string, Set<string>> = new Map();

  /**
   * Add or update secrets in the registry.
   *
   * @param secrets - Dictionary mapping secret keys to values or callable functions
   */
  updateSecrets(secrets: Record<string, SecretValue>): void {
    for (const [key, value] of Object.entries(secrets)) {
      this.secretSources.set(key, wrapSecret(value));
    }
  }

  /**
   * Remove a secret from the registry.
   *
   * @param key - The secret key to remove
   */
  removeSecret(key: string): void {
    this.secretSources.delete(key);
    this.exportedValues.delete(key);
  }

  /**
   * Clear all secrets from the registry.
   */
  clearSecrets(): void {
    this.secretSources.clear();
    this.exportedValues.clear();
  }

  /**
   * Get the number of registered secrets.
   */
  get size(): number {
    return this.secretSources.size;
  }

  /**
   * Get all registered secret keys.
   */
  get keys(): string[] {
    return Array.from(this.secretSources.keys());
  }

  /**
   * Find all secret keys mentioned in the given text.
   * Uses case-insensitive matching.
   *
   * @param text - The text to search for secret keys
   * @returns Set of secret keys found in the text
   */
  findSecretsInText(text: string): Set<string> {
    const foundKeys = new Set<string>();
    const lowerText = text.toLowerCase();

    for (const key of this.secretSources.keys()) {
      if (lowerText.includes(key.toLowerCase())) {
        foundKeys.add(key);
      }
    }

    return foundKeys;
  }

  /**
   * Get secrets that should be exported as environment variables for a command.
   *
   * @param command - The bash command to check for secret references
   * @returns Dictionary of environment variables to export (key -> value)
   */
  getSecretsAsEnvVars(command: string): Record<string, string> {
    const entries: Array<[string, string]> = [];

    const found = this.findSecretsInText(command);
    for (const [key, source] of this.secretSources) {
      if (!found.has(key)) continue;
      const value = source.getValue();
      if (value) {
        entries.push([key, value]);
        let values = this.exportedValues.get(key);
        if (!values) this.exportedValues.set(key, (values = new Set()));
        values.add(value);
      }
    }

    // fromEntries makes every key an own property, `__proto__` included.
    return Object.fromEntries(entries);
  }

  /**
   * Mask secret values in the given text.
   *
   * Masks the current value of every registered secret, and every value
   * already exported for it. Every character inside an occurrence of one of
   * those values is hidden, overlapping occurrences included; each maximal run
   * of overlapping occurrences becomes one '<secret-hidden>'.
   *
   * @param text - The text to mask secrets in
   * @returns Text with secret values replaced by <secret-hidden>
   */
  maskSecretsInOutput(text: string): string {
    if (!text) {
      return text;
    }

    const known = new Set<string>();
    for (const [key, source] of this.secretSources) {
      const value = source.getValue();
      if (value) known.add(value);
      for (const exported of this.exportedValues.get(key) ?? []) known.add(exported);
    }

    // Occurrences as [start, end) intervals, then overlapping ones merged.
    const intervals: Array<[number, number]> = [];
    for (const value of known) {
      for (let at = text.indexOf(value); at !== -1; at = text.indexOf(value, at + 1)) {
        intervals.push([at, at + value.length]);
      }
    }
    if (intervals.length === 0) return text;
    intervals.sort((a, b) => a[0] - b[0]);

    let masked = '';
    let kept = 0;
    let [runStart, runEnd] = intervals[0];
    for (const [start, end] of intervals.slice(1)) {
      if (start < runEnd) {
        runEnd = Math.max(runEnd, end);
        continue;
      }
      masked += text.slice(kept, runStart) + '<secret-hidden>';
      kept = runEnd;
      [runStart, runEnd] = [start, end];
    }
    return masked + text.slice(kept, runStart) + '<secret-hidden>' + text.slice(runEnd);
  }

  /**
   * Check if a specific secret key is registered.
   *
   * @param key - The secret key to check
   * @returns True if the key is registered
   */
  hasSecret(key: string): boolean {
    return this.secretSources.has(key);
  }

  /**
   * Serialize the registry state for persistence.
   * Note: Callable secrets cannot be serialized and will be omitted.
   * Secret values are redacted by default for security.
   *
   * @param exposeSecrets - If true, include actual secret values (use with caution!)
   * @returns Serialized registry state
   */
  serialize(exposeSecrets: boolean = false): Record<string, string | null> {
    const entries = Array.from(this.secretSources, ([key, source]): [string, string | null] => {
      // Callable secrets can't be serialized
      if (source.kind === 'callable') return [key, null];
      return [key, exposeSecrets ? source.getValue() : '**********'];
    });
    // fromEntries makes every key an own property, `__proto__` included.
    return Object.fromEntries(entries);
  }

  /**
   * Restore secrets from serialized state.
   * Only static secrets can be restored.
   *
   * @param state - Previously serialized state
   */
  deserialize(state: Record<string, string | null>): void {
    for (const [key, value] of Object.entries(state)) {
      if (value !== null && value !== '**********') {
        this.secretSources.set(key, new StaticSecretSource(value));
      }
    }
  }
}
