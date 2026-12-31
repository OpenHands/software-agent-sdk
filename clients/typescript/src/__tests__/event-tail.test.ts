import { ConversationEventTail } from '../index';
import type { ConversationEventSearcher, Event, EventPage } from '../index';
import type { ConversationEventSearchOptions } from '../models/conversation';

/** In-memory stand-in for `GET /events/search` with the server's paging rules. */
class FakeEventLog implements ConversationEventSearcher {
  events: Event[] = [];
  requests: ConversationEventSearchOptions[] = [];
  readsPerRequest: number[] = [];

  add(...ids: string[]): void {
    for (const id of ids) {
      this.events.push({
        id,
        kind: 'MessageEvent',
        timestamp: `2026-12-22T12:00:${id.padStart(2, '0')}`,
      });
    }
  }

  async searchEvents(
    _id: string,
    options: ConversationEventSearchOptions = {}
  ): Promise<EventPage> {
    this.requests.push(options);
    const limit = options.limit ?? 100;
    const reverse = options.sort_order === 'TIMESTAMP_DESC';
    let start = options.page_id ? this.events.findIndex((e) => e.id === options.page_id) : -1;
    if (start === -1) start = reverse ? this.events.length - 1 : 0;
    const items: Event[] = [];
    let reads = 0;
    for (let i = start; reverse ? i >= 0 : i < this.events.length; i += reverse ? -1 : 1) {
      const event = this.events[i];
      reads += 1;
      if (options.timestamp__gte && event.timestamp < options.timestamp__gte) continue;
      if (items.length >= limit) {
        this.readsPerRequest.push(reads);
        return { items, next_page_id: event.id };
      }
      items.push(event);
    }
    this.readsPerRequest.push(reads);
    return { items };
  }
}

const ids = (events: Event[]) => events.map((event) => event.id);

describe('ConversationEventTail', () => {
  it('starts after the newest event and returns each later event once, in order', async () => {
    const log = new FakeEventLog();
    log.add('1', '2', '3');
    const tail = new ConversationEventTail(log, 'c1', { pageSize: 2 });

    expect(await tail.poll()).toEqual([]);
    log.add('4', '5', '6', '7', '8');
    expect(ids(await tail.poll())).toEqual(['4', '5', '6', '7', '8']);
    expect(await tail.poll()).toEqual([]);
    log.add('9');
    expect(ids(await tail.poll())).toEqual(['9']);
    expect(tail.lastEvent?.id).toBe('9');
  });

  it('reads only from its position, however long the history', async () => {
    const log = new FakeEventLog();
    for (let i = 1; i <= 5000; i += 1) log.add(String(i));
    const tail = new ConversationEventTail(log, 'c1', { pageSize: 50 });

    await tail.poll();
    log.add('5001', '5002');
    log.readsPerRequest = [];
    expect(ids(await tail.poll())).toEqual(['5001', '5002']);

    expect(Math.max(...log.readsPerRequest)).toBeLessThanOrEqual(3);
  });

  it('returns at most maxEventsPerPoll and the rest with the next poll', async () => {
    const log = new FakeEventLog();
    const tail = new ConversationEventTail(log, 'c1', { pageSize: 2, maxEventsPerPoll: 3 });
    await tail.poll();
    log.add('1', '2', '3', '4', '5');

    expect(ids(await tail.poll())).toEqual(['1', '2', '3']);
    expect(ids(await tail.poll())).toEqual(['4', '5']);
  });

  it('resumes after a saved position', async () => {
    const log = new FakeEventLog();
    log.add('1', '2', '3', '4');

    const tail = new ConversationEventTail(log, 'c1', { after: log.events[1] });

    expect(ids(await tail.poll())).toEqual(['3', '4']);
  });

  it('reads on from the timestamp when its last event is gone, without repeats', async () => {
    const log = new FakeEventLog();
    log.events = [
      { id: 'a', kind: 'MessageEvent', timestamp: '2026-12-22T12:00:01' },
      { id: 'b', kind: 'MessageEvent', timestamp: '2026-12-22T12:00:02' },
      { id: 'c', kind: 'MessageEvent', timestamp: '2026-12-22T12:00:02' },
    ];
    const tail = new ConversationEventTail(log, 'c1', {
      after: { id: 'gone', timestamp: '2026-12-22T12:00:02' },
    });
    log.events.push({ id: 'd', kind: 'MessageEvent', timestamp: '2026-12-22T12:00:03' });

    expect(ids(await tail.poll())).toEqual(['b', 'c', 'd']);
    log.events = log.events.filter((event) => event.id !== 'd');
    log.events.push({ id: 'e', kind: 'MessageEvent', timestamp: '2026-12-22T12:00:03' });
    expect(ids(await tail.poll())).toEqual(['e']);
    expect(log.requests.at(-1)).toMatchObject({ timestamp__gte: '2026-12-22T12:00:03' });
  });

  it('returns every event of a conversation that was empty when it started', async () => {
    const log = new FakeEventLog();
    const tail = new ConversationEventTail(log, 'c1');

    expect(await tail.poll()).toEqual([]);
    log.add('1', '2');
    expect(ids(await tail.poll())).toEqual(['1', '2']);
  });

  it('passes call options to every request', async () => {
    const log = new FakeEventLog();
    const spy = vi.spyOn(log, 'searchEvents');
    const signal = new AbortController().signal;
    const tail = new ConversationEventTail(log, 'c1');

    await tail.poll({ signal });
    log.add('1');
    await tail.poll({ signal });

    for (const call of spy.mock.calls) expect(call[2]).toEqual({ signal });
  });

  it('rejects a page size or poll size that is not a positive integer', () => {
    const log = new FakeEventLog();
    expect(() => new ConversationEventTail(log, 'c1', { pageSize: 0 })).toThrow('pageSize');
    expect(() => new ConversationEventTail(log, 'c1', { maxEventsPerPoll: 1.5 })).toThrow(
      'maxEventsPerPoll'
    );
  });
});
