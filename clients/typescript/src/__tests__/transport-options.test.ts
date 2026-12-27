import type { Mock } from 'vitest';
import * as http from 'node:http';
import type { AddressInfo } from 'node:net';
import { ConversationManager, HttpClient, RemoteWorkspace } from '../index';
import type { FetchLike } from '../index';
import { AgentServerClient, BashClient, ConversationClient } from '../clients';

const HOST = 'http://agent.test';

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  });
}

function hostFetch(body: unknown = { success: true }): Mock<FetchLike> {
  return vi.fn<FetchLike>(async () => jsonResponse(body));
}

describe('custom fetch option', () => {
  const globalFetch = vi.fn(async () => {
    throw new Error('the global fetch must not be used');
  });

  beforeEach(() => {
    vi.stubGlobal('fetch', globalFetch);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    globalFetch.mockClear();
  });

  it('sends ConversationClient requests through the given fetch', async () => {
    const fetch = hostFetch({ id: 'c1' });
    const client = new ConversationClient({ host: HOST, apiKey: 'key', fetch });

    await client.getConversation('c1');

    expect(fetch).toHaveBeenCalledTimes(1);
    const [url, init] = fetch.mock.calls[0];
    expect(url).toBe(`${HOST}/api/conversations/c1`);
    expect((init.headers as Record<string, string>)['X-Session-API-Key']).toBe('key');
    expect(init.signal).toBeInstanceOf(AbortSignal);
    expect(globalFetch).not.toHaveBeenCalled();
  });

  it('passes the fetch to every namespace of AgentServerClient and its raw requests', async () => {
    const fetch = hostFetch({});
    const client = new AgentServerClient({ host: HOST, fetch });

    await client.server.getServerInfo();
    await client.conversations.runConversation('c1');
    await client.request({ method: 'GET', path: '/x', hostOverride: 'http://runtime.test' });

    expect(fetch.mock.calls.map(([url]) => url)).toEqual([
      `${HOST}/server_info`,
      `${HOST}/api/conversations/c1/run`,
      'http://runtime.test/x',
    ]);
    expect(globalFetch).not.toHaveBeenCalled();
  });

  it('passes the fetch from ConversationManager to the conversations it creates', async () => {
    const fetch = vi.fn<FetchLike>(async (url) =>
      String(url).endsWith('/api/conversations')
        ? jsonResponse({ id: 'c1', agent: {}, workspace: { working_dir: '/w' } })
        : jsonResponse({ success: true })
    );
    const manager = new ConversationManager({ host: HOST, fetch });

    const conversation = await manager.createConversation({ kind: 'Agent' } as never);
    await conversation.run();

    expect(fetch.mock.calls.map(([url]) => url)).toEqual([
      `${HOST}/api/conversations`,
      `${HOST}/api/conversations/c1/run`,
    ]);
    expect(conversation.workspace.fetch).toBe(fetch);
    expect(globalFetch).not.toHaveBeenCalled();
  });

  it('passes the fetch from RemoteWorkspace to its bash client', async () => {
    const fetch = hostFetch({ items: [] });
    const workspace = new RemoteWorkspace({ host: HOST, workingDir: '/w', fetch });

    await workspace.bash.searchEvents();

    expect(fetch).toHaveBeenCalledTimes(1);
    expect(globalFetch).not.toHaveBeenCalled();
  });

  it('refuses a GET request with a body rather than send it around the given fetch', async () => {
    const fetch = hostFetch([]);
    const bash = new BashClient({ host: HOST, fetch });

    await expect(bash.batchGetEvents(['e1'])).rejects.toThrow(/custom fetch cannot send/);
    expect(fetch).not.toHaveBeenCalled();
  });

  it('keeps using the global fetch when no fetch is given', async () => {
    globalFetch.mockImplementationOnce(async () => jsonResponse({ ok: true }));
    const client = new HttpClient({ baseUrl: HOST });

    await expect(client.get('/x')).resolves.toMatchObject({ data: { ok: true } });
    expect(globalFetch).toHaveBeenCalledTimes(1);
  });
});

describe('per-call options', () => {
  function hangingFetch(): Mock<FetchLike> {
    return vi.fn<FetchLike>(
      (_url, init) =>
        new Promise<Response>((_resolve, reject) => {
          const signal = init.signal as AbortSignal;
          if (signal.aborted) reject(signal.reason);
          signal.addEventListener('abort', () => reject(signal.reason));
        })
    );
  }

  it('cancels a call when its signal aborts, with the abort reason and not a timeout', async () => {
    const fetch = hangingFetch();
    const client = new ConversationClient({ host: HOST, fetch });
    const controller = new AbortController();
    const reason = new Error('run cancelled');

    const pending = client.sendEvent(
      'c1',
      { role: 'user' },
      { run: true },
      {
        signal: controller.signal,
      }
    );
    controller.abort(reason);

    await expect(pending).rejects.toBe(reason);
  });

  it('rejects at once when the signal has already aborted', async () => {
    const fetch = hangingFetch();
    const client = new ConversationClient({ host: HOST, fetch });

    await expect(
      client.runConversation('c1', { signal: AbortSignal.abort() })
    ).rejects.toMatchObject({ name: 'AbortError' });
  });

  it('applies a per-call timeout that overrides the client timeout', async () => {
    const fetch = hangingFetch();
    const client = new ConversationClient({ host: HOST, fetch, timeout: 60_000 });

    await expect(client.getConversation('c1', { timeout: 20 })).rejects.toThrow(
      'Request timeout after 20ms'
    );
  });

  it('lets a per-call timeout override a method default timeout', async () => {
    const fetch = hangingFetch();
    const workspace = new RemoteWorkspace({ host: HOST, workingDir: '/w', fetch });

    await expect(
      workspace.executeCommand('sleep 60', undefined, 60, { timeout: 20 })
    ).rejects.toThrow('Request timeout after 20ms');
  });

  it('passes the signal through RemoteConversation and ConversationManager calls', async () => {
    const fetch = vi.fn<FetchLike>(async (url) =>
      String(url).endsWith('/api/conversations')
        ? jsonResponse({ id: 'c1', agent: {}, workspace: { working_dir: '/w' } })
        : jsonResponse({ success: true })
    );
    const manager = new ConversationManager({ host: HOST, fetch });
    const signal = new AbortController().signal;

    const conversation = await manager.createConversation(
      { kind: 'Agent' } as never,
      {},
      { signal }
    );
    await conversation.run({ signal });
    await conversation.sendMessage('hi', { signal });

    expect(fetch).toHaveBeenCalledTimes(3);
    for (const [, init] of fetch.mock.calls) {
      const combined = init.signal as AbortSignal;
      expect(combined.aborted).toBe(false);
    }
    const controller = new AbortController();
    const pending = conversation.pause({ signal: controller.signal });
    const [, init] = fetch.mock.calls[3];
    controller.abort();
    expect((init.signal as AbortSignal).aborted).toBe(true);
    await pending;
  });
});

describe('per-call signal on a GET request with a body', () => {
  it('destroys the request and rejects with the abort reason', async () => {
    const server = http.createServer(() => {
      // Never answers.
    });
    await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
    const { port } = server.address() as AddressInfo;
    try {
      const bash = new BashClient({ host: `http://127.0.0.1:${port}` });
      const controller = new AbortController();
      const reason = new Error('stop');

      const pending = bash.batchGetEvents(['e1'], { signal: controller.signal });
      setTimeout(() => controller.abort(reason), 20);

      await expect(pending).rejects.toBe(reason);
    } finally {
      server.closeAllConnections();
      await new Promise<void>((resolve) => server.close(() => resolve()));
    }
  });

  it('rejects with the abort reason when the signal aborts while the request is being set up', async () => {
    let requests = 0;
    const server = http.createServer((_req, res) => {
      requests += 1;
      res.writeHead(200, { 'Content-Type': 'application/json' });
      res.end('[null]');
    });
    await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
    const { port } = server.address() as AddressInfo;
    try {
      const bash = new BashClient({ host: `http://127.0.0.1:${port}` });
      const controller = new AbortController();
      const reason = new Error('stop during setup');

      const pending = bash.batchGetEvents(['e1'], { signal: controller.signal });
      controller.abort(reason);

      await expect(pending).rejects.toBe(reason);
      expect(requests).toBe(0);
    } finally {
      server.closeAllConnections();
      await new Promise<void>((resolve) => server.close(() => resolve()));
    }
  });

  it('rejects with the abort reason when the signal aborts while credentials resolve', async () => {
    let requests = 0;
    const server = http.createServer((_req, res) => {
      requests += 1;
      res.writeHead(200, { 'Content-Type': 'application/json' });
      res.end('[null]');
    });
    await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
    const { port } = server.address() as AddressInfo;
    const controller = new AbortController();
    const reason = new Error('stop while authenticating');
    try {
      const bash = new BashClient({
        host: `http://127.0.0.1:${port}`,
        apiKeyProvider: async () => {
          controller.abort(reason);
          return 'key';
        },
      });

      const pending = bash.batchGetEvents(['e1'], { signal: controller.signal });

      await expect(pending).rejects.toBe(reason);
      expect(requests).toBe(0);
    } finally {
      server.closeAllConnections();
      await new Promise<void>((resolve) => server.close(() => resolve()));
    }
  });
});
