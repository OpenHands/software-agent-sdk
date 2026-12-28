import { HttpError, isHttpError, isRunNotStartedError, RunNotStartedError } from '../index';
import type { FetchLike } from '../index';
import { ConversationClient } from '../clients';

const HOST = 'http://agent.test';

function respond(status: number, body: unknown, headers: Record<string, string> = {}): FetchLike {
  return async () =>
    new Response(JSON.stringify(body), {
      status,
      headers: { 'content-type': 'application/json', ...headers },
    });
}

const capacityFull = respond(
  429,
  { detail: 'Message saved but server run capacity is full' },
  { 'Retry-After': '7' }
);

describe('RunNotStartedError', () => {
  it('is raised when a message sent with run: true is saved but the run cannot start', async () => {
    const client = new ConversationClient({ host: HOST, fetch: capacityFull });

    const error = await client.sendEvent('c1', { role: 'user', content: [] }, { run: true }).then(
      () => undefined,
      (e: unknown) => e
    );

    expect(error).toBeInstanceOf(RunNotStartedError);
    expect(isRunNotStartedError(error)).toBe(true);
    expect(isHttpError(error)).toBe(true);
    expect(error).toMatchObject({ status: 429, retryAfterMs: 7000 });
  });

  it('honours run: true given inside the event itself', async () => {
    const client = new ConversationClient({ host: HOST, fetch: capacityFull });

    await expect(client.sendEvent('c1', { role: 'user', run: true })).rejects.toBeInstanceOf(
      RunNotStartedError
    );
  });

  it('keeps a plain HttpError for a 429 when the message did not ask to run', async () => {
    const client = new ConversationClient({ host: HOST, fetch: capacityFull });

    const error = await client.sendEvent('c1', { role: 'user' }, { run: false }).catch((e) => e);

    expect(isHttpError(error)).toBe(true);
    expect(isRunNotStartedError(error)).toBe(false);
  });

  it('keeps other failures of a run: true message as they are', async () => {
    const client = new ConversationClient({
      host: HOST,
      fetch: respond(409, { detail: 'Gateway run in progress; message not saved' }),
    });

    const error = await client.sendEvent('c1', { role: 'user' }, { run: true }).catch((e) => e);

    expect(error).toBeInstanceOf(HttpError);
    expect(isRunNotStartedError(error)).toBe(false);
  });

  it('is raised when an ask_user answer is saved but the run cannot start', async () => {
    const client = new ConversationClient({ host: HOST, fetch: capacityFull });

    await expect(
      client.answerUserInput('c1', 'ask-1', { action: 'decline' })
    ).rejects.toBeInstanceOf(RunNotStartedError);
  });

  it('is recognised across package copies by its brand, not by instanceof', () => {
    const original = new RunNotStartedError(new HttpError(429, 'Too Many Requests'));
    const foreign = Object.create(Object.getPrototypeOf(new HttpError(429, 'x')));
    for (const symbol of Object.getOwnPropertySymbols(original)) {
      Object.defineProperty(foreign, symbol, { value: true });
    }

    expect(isRunNotStartedError(foreign)).toBe(true);
    expect(isRunNotStartedError(new HttpError(429, 'Too Many Requests'))).toBe(false);
  });
});

describe('HttpError.retryAfterMs', () => {
  const withRetryAfter = (value: string) =>
    new HttpError(429, 'Too Many Requests', null, undefined, { 'retry-after': value });

  it('reads delay seconds', () => {
    expect(withRetryAfter('30').retryAfterMs).toBe(30_000);
  });

  it('reads an HTTP date', () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-12-22T12:00:00Z'));
    try {
      expect(withRetryAfter('Tue, 22 Dec 2026 12:00:05 GMT').retryAfterMs).toBe(5000);
      expect(withRetryAfter('Tue, 22 Dec 2026 11:00:00 GMT').retryAfterMs).toBe(0);
    } finally {
      vi.useRealTimers();
    }
  });

  it('is undefined without a readable header', () => {
    expect(new HttpError(429, 'Too Many Requests').retryAfterMs).toBeUndefined();
    expect(withRetryAfter('soon').retryAfterMs).toBeUndefined();
    expect(withRetryAfter('-5').retryAfterMs).toBeUndefined();
  });
});
