/**
 * Edits to a conversation's tags, shared by
 * `ConversationClient.updateConversationTags` and
 * `CloudClient.updateConversationTags`: a string sets the key, `null` deletes
 * it, and keys left out keep their current values.
 */
export type ConversationTagPatch = Record<string, string | null>;

/**
 * The server accepted a tag save, but the stored tags do not show every edit,
 * for example because the server owns the key. `keys` lists the edits that did
 * not stick; `tags` holds the tags as read back.
 */
export class ConversationTagsNotAppliedError extends Error {
  readonly keys: string[];
  readonly tags: Record<string, string>;

  constructor(keys: string[], tags: Record<string, string>) {
    super(`The server did not save these conversation tag edits: ${keys.join(', ')}`);
    this.name = 'ConversationTagsNotAppliedError';
    this.keys = keys;
    this.tags = tags;
    Object.setPrototypeOf(this, ConversationTagsNotAppliedError.prototype);
  }
}

/** Rejects values other than a string or `null`, e.g. `undefined` from untyped callers. */
export function validateConversationTagPatch(patch: ConversationTagPatch): void {
  for (const [key, value] of Object.entries(patch)) {
    if (value !== null && typeof value !== 'string') {
      throw new TypeError(`Tag '${key}' must be a string, or null to delete it`);
    }
  }
}

export function applyConversationTagPatch(
  current: Record<string, string>,
  patch: ConversationTagPatch
): Record<string, string> {
  const tags = { ...current };
  for (const [key, value] of Object.entries(patch)) {
    if (value === null) delete tags[key];
    else tags[key] = value;
  }
  return tags;
}

export function assertConversationTagPatchApplied(
  patch: ConversationTagPatch,
  tags: Record<string, string>
): void {
  const missed = Object.entries(patch)
    .filter(([key, value]) => {
      const has = Object.prototype.hasOwnProperty.call(tags, key);
      return value === null ? has : !has || tags[key] !== value;
    })
    .map(([key]) => key);
  if (missed.length > 0) throw new ConversationTagsNotAppliedError(missed, tags);
}
