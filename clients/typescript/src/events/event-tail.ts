/**
 * Reads a conversation's new events by polling, without reading its history.
 */

import type { CallOptions } from '../client/http-client';
import type { ConversationEventSearchOptions } from '../models/conversation';
import type { Event, EventPage } from '../types/base';

/** The one method of `ConversationClient` the tail needs. */
export interface ConversationEventSearcher {
  searchEvents(
    conversationId: string,
    options?: ConversationEventSearchOptions,
    callOptions?: CallOptions
  ): Promise<EventPage>;
}

/** Where a tail starts: the last event the caller already has. */
export type EventTailPosition = Pick<Event, 'id' | 'timestamp'>;

export interface ConversationEventTailOptions {
  /**
   * The last event the caller already has, for example one saved before a
   * restart. The first poll returns the events after it. Omit to start after
   * the newest event at the first poll.
   */
  after?: EventTailPosition;
  /** Events per request. Defaults to 100. */
  pageSize?: number;
  /**
   * Most events one {@link ConversationEventTail.poll} returns. Later events
   * come with the next poll. Defaults to 1000.
   */
  maxEventsPerPoll?: number;
}

/**
 * Polls a conversation for the events added since the last poll, in order and
 * each once. Every request is bounded: the tail continues from the last
 * event it returned (the server finds it by id), so a poll reads only new
 * events however long the conversation is. If that event is no longer in the
 * conversation's event list (for example after the conversation navigated to
 * another branch), the tail reads on from its timestamp instead and skips the
 * events it already returned at that timestamp.
 *
 * ```typescript
 * const tail = new ConversationEventTail(client.conversations, conversationId);
 * for (;;) {
 *   for (const event of await tail.poll({ signal })) handle(event);
 *   await sleep(1000);
 * }
 * ```
 */
export class ConversationEventTail {
  private readonly pageSize: number;
  private readonly maxEventsPerPoll: number;
  private position?: EventTailPosition;
  private started: boolean;
  /** Ids returned so far whose timestamp equals `position.timestamp`. */
  private idsAtPosition = new Set<string>();

  constructor(
    private readonly client: ConversationEventSearcher,
    private readonly conversationId: string,
    options: ConversationEventTailOptions = {}
  ) {
    this.pageSize = positiveInteger(options.pageSize ?? 100, 'pageSize');
    this.maxEventsPerPoll = positiveInteger(options.maxEventsPerPoll ?? 1000, 'maxEventsPerPoll');
    this.position = options.after;
    this.started = options.after !== undefined;
    if (options.after) this.idsAtPosition.add(options.after.id);
  }

  /** The last event the tail returned (or started after); save it to resume later. */
  get lastEvent(): EventTailPosition | undefined {
    return this.position && { id: this.position.id, timestamp: this.position.timestamp };
  }

  /** The events added since the last poll, oldest first, at most `maxEventsPerPoll`. */
  async poll(callOptions?: CallOptions): Promise<Event[]> {
    if (!this.started) {
      await this.startAtNewest(callOptions);
      return [];
    }
    if (!this.position) return this.read({}, callOptions);

    const fromPosition = await this.search({ page_id: this.position.id }, callOptions);
    if (fromPosition.items[0]?.id === this.position.id) {
      return this.read({ page_id: this.position.id }, callOptions, fromPosition);
    }
    return this.read({ timestamp__gte: this.position.timestamp }, callOptions);
  }

  private async startAtNewest(callOptions?: CallOptions): Promise<void> {
    const page = await this.client.searchEvents(
      this.conversationId,
      { sort_order: 'TIMESTAMP_DESC', limit: 1 },
      callOptions
    );
    const newest = page.items[0];
    if (newest) this.advance(newest);
    this.started = true;
  }

  private async read(
    filter: ConversationEventSearchOptions,
    callOptions?: CallOptions,
    firstPage?: EventPage
  ): Promise<Event[]> {
    const events: Event[] = [];
    let page = firstPage ?? (await this.search(filter, callOptions));
    for (;;) {
      for (const event of page.items) {
        if (this.idsAtPosition.has(event.id)) continue;
        events.push(event);
        this.advance(event);
        if (events.length >= this.maxEventsPerPoll) return events;
      }
      if (!page.next_page_id) return events;
      page = await this.search({ ...filter, page_id: page.next_page_id }, callOptions);
    }
  }

  private search(
    filter: ConversationEventSearchOptions,
    callOptions?: CallOptions
  ): Promise<EventPage> {
    return this.client.searchEvents(
      this.conversationId,
      { ...filter, sort_order: 'TIMESTAMP', limit: this.pageSize },
      callOptions
    );
  }

  private advance(event: Event): void {
    if (event.timestamp !== this.position?.timestamp) this.idsAtPosition.clear();
    this.idsAtPosition.add(event.id);
    this.position = { id: event.id, timestamp: event.timestamp };
  }
}

function positiveInteger(value: number, name: string): number {
  if (!Number.isInteger(value) || value < 1) {
    throw new Error(`${name} must be a positive integer`);
  }
  return value;
}
