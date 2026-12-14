import { AgentServerClient } from '../clients';
import { CredentialRefreshError } from '../client/credentials';
import { ConversationEventStream } from '../client/conversation-event-stream';
import { HttpClient } from '../client/http-client';
import { BashWebSocketClient } from '../events/bash-websocket-client';
import { RemoteWorkspace } from '../workspace/remote-workspace';

class Socket {
  static instances: Socket[] = [];
  readyState = 0;
  onopen: ((event: Event) => void) | null = null;
  onclose: ((event: CloseEvent) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;
  send = vi.fn();
  close = vi.fn(() => {
    this.readyState = 3;
    this.onclose?.({ code: 1000, reason: '' } as CloseEvent);
  });
  constructor(readonly url: string) {
    Socket.instances.push(this);
  }
  open() {
    this.readyState = 1;
    this.onopen?.(new Event('open'));
  }
}

function jsonResponse() {
  return new Response(JSON.stringify({ ok: true }), {
    status: 200,
    headers: { 'content-type': 'application/json' },
  });
}

function sentHeaders(fetchMock: ReturnType<typeof vi.fn>, call: number): Record<string, string> {
  return fetchMock.mock.calls[call][1].headers;
}

function counter(prefix = 'token') {
  let n = 0;
  return vi.fn(() => `${prefix}-${++n}`);
}

describe('refreshable credentials', () => {
  let fetchMock: ReturnType<typeof vi.fn>;
  beforeEach(() => {
    fetchMock = vi.fn(async () => jsonResponse());
    vi.stubGlobal('fetch', fetchMock);
  });
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  describe('HttpClient', () => {
    it('asks the provider for a credential on every request', async () => {
      const client = new HttpClient({ baseUrl: 'http://agent.test', apiKeyProvider: counter() });
      await client.get('/a');
      await client.get('/b');
      expect(sentHeaders(fetchMock, 0)['X-Session-API-Key']).toBe('token-1');
      expect(sentHeaders(fetchMock, 1)['X-Session-API-Key']).toBe('token-2');
    });

    it('awaits an async provider and sends bearer when configured', async () => {
      const client = new HttpClient({
        baseUrl: 'http://agent.test',
        apiKeyProvider: async () => 'jwt-abc',
        authScheme: 'bearer',
      });
      await client.post('/a', { x: 1 });
      const headers = sentHeaders(fetchMock, 0);
      expect(headers.Authorization).toBe('Bearer jwt-abc');
      expect(headers['X-Session-API-Key']).toBeUndefined();
    });

    it('prefers the provider over a static key', async () => {
      const client = new HttpClient({
        baseUrl: 'http://agent.test',
        apiKey: 'static',
        apiKeyProvider: () => 'dynamic',
      });
      await client.get('/a');
      expect(sentHeaders(fetchMock, 0)['X-Session-API-Key']).toBe('dynamic');
    });

    it('keeps a static key unchanged and sends it without waiting', () => {
      const client = new HttpClient({ baseUrl: 'http://agent.test', apiKey: 'static' });
      void client.get('/a');
      expect(fetchMock).toHaveBeenCalledTimes(1);
      expect(sentHeaders(fetchMock, 0)['X-Session-API-Key']).toBe('static');
    });

    it('sends a static key as bearer when asked', async () => {
      const client = new HttpClient({
        baseUrl: 'http://agent.test',
        apiKey: 'jwt-static',
        authScheme: 'bearer',
      });
      await client.get('/a');
      expect(sentHeaders(fetchMock, 0).Authorization).toBe('Bearer jwt-static');
    });

    it.each([
      ['throws', () => Promise.reject(new Error('issuer down'))],
      ['returns nothing', () => ''],
    ])(
      'surfaces a clear error, without calling the server, when the provider %s',
      async (_n, p) => {
        const client = new HttpClient({ baseUrl: 'http://agent.test', apiKeyProvider: p });
        await expect(client.get('/a')).rejects.toBeInstanceOf(CredentialRefreshError);
        expect(fetchMock).not.toHaveBeenCalled();
      }
    );

    it('recovers when the provider works again', async () => {
      const provider = vi
        .fn<() => string>()
        .mockImplementationOnce(() => {
          throw new Error('issuer down');
        })
        .mockReturnValue('jwt-ok');
      const client = new HttpClient({ baseUrl: 'http://agent.test', apiKeyProvider: provider });
      await expect(client.get('/a')).rejects.toThrow(/issuer down/);
      await client.get('/a');
      expect(sentHeaders(fetchMock, 0)['X-Session-API-Key']).toBe('jwt-ok');
    });
  });

  describe('aggregate and workspace clients', () => {
    it('AgentServerClient refreshes for namespaced clients and honours authMode', async () => {
      const client = new AgentServerClient({
        host: 'http://agent.test',
        apiKeyProvider: counter(),
        authScheme: 'bearer',
      });
      await client.server.getServerInfo();
      await client.request({ method: 'GET', path: '/health' });
      await client.request({ method: 'GET', path: '/health', authMode: 'none' });
      expect(sentHeaders(fetchMock, 0).Authorization).toBe('Bearer token-1');
      expect(sentHeaders(fetchMock, 1).Authorization).toBe('Bearer token-2');
      expect(sentHeaders(fetchMock, 2).Authorization).toBeUndefined();
    });

    it('RemoteWorkspace passes the provider to its runtime clients', async () => {
      const workspace = new RemoteWorkspace({
        host: 'http://agent.test',
        workingDir: '/work',
        apiKeyProvider: counter('ws'),
      });
      await workspace.bash.searchEvents();
      await workspace.bash.searchEvents();
      expect(sentHeaders(fetchMock, 0)['X-Session-API-Key']).toBe('ws-1');
      expect(sentHeaders(fetchMock, 1)['X-Session-API-Key']).toBe('ws-2');
    });
  });
});

describe('refreshable credentials over WebSockets', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.spyOn(Math, 'random').mockReturnValue(0);
    vi.stubGlobal('WebSocket', Socket);
    Socket.instances = [];
  });
  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  describe('ConversationEventStream', () => {
    const url = 'wss://agent.test/sockets/events/conv-1';

    it('presents a fresh credential on each reconnect and is connected only after the auth frame', async () => {
      const provider = counter('jwt');
      const onOpen = vi.fn(() => {
        expect(Socket.instances.at(-1)?.send).toHaveBeenCalledTimes(1);
      });
      const stream = new ConversationEventStream({
        url,
        apiKeyProvider: provider,
        authScheme: 'bearer',
        reconnect: { enabled: true },
        onOpen,
      });
      stream.start();
      Socket.instances[0].open();
      expect(onOpen).not.toHaveBeenCalled();
      await vi.advanceTimersByTimeAsync(0);
      expect(Socket.instances[0].send).toHaveBeenCalledWith(
        JSON.stringify({ type: 'auth', token: 'jwt-1' })
      );
      expect(onOpen).toHaveBeenCalledTimes(1);

      Socket.instances[0].readyState = 3;
      Socket.instances[0].onclose?.({ code: 1006, reason: '' } as CloseEvent);
      await vi.advanceTimersByTimeAsync(2_000);
      Socket.instances[1].open();
      await vi.advanceTimersByTimeAsync(0);
      expect(Socket.instances[1].send).toHaveBeenCalledWith(
        JSON.stringify({ type: 'auth', token: 'jwt-2' })
      );
      stream.stop();
    });

    it('reports the refresh failure, closes the socket and retries', async () => {
      const provider = vi
        .fn<() => string>()
        .mockImplementationOnce(() => {
          throw new Error('issuer down');
        })
        .mockReturnValue('jwt-2');
      const states: Array<Error | null> = [];
      const stream = new ConversationEventStream({
        url,
        apiKeyProvider: provider,
        reconnect: { enabled: true },
        onStateChange: (state) => states.push(state.error),
      });
      stream.start();
      Socket.instances[0].open();
      await vi.advanceTimersByTimeAsync(0);
      expect(Socket.instances[0].send).not.toHaveBeenCalled();
      expect(Socket.instances[0].close).toHaveBeenCalled();
      expect(states.some((error) => error instanceof CredentialRefreshError)).toBe(true);

      await vi.advanceTimersByTimeAsync(2_000);
      Socket.instances[1].open();
      await vi.advanceTimersByTimeAsync(0);
      expect(Socket.instances[1].send).toHaveBeenCalledWith(
        JSON.stringify({ type: 'auth', session_api_key: 'jwt-2' })
      );
      stream.stop();
    });

    it('keeps the static key behaviour: first frame sent on open, same tick', () => {
      const stream = new ConversationEventStream({ url, sessionApiKey: 'static' });
      stream.start();
      Socket.instances[0].open();
      expect(Socket.instances[0].send).toHaveBeenCalledWith(
        JSON.stringify({ type: 'auth', session_api_key: 'static' })
      );
      stream.stop();
    });
  });

  describe('BashWebSocketClient', () => {
    it('authenticates with a first frame instead of the URL when a provider is set', async () => {
      const client = new BashWebSocketClient({
        host: 'https://agent.test',
        callback: vi.fn(),
        apiKeyProvider: counter('jwt'),
        authScheme: 'bearer',
      });
      client.start();
      expect(Socket.instances[0].url).toBe('wss://agent.test/sockets/bash-events');
      Socket.instances[0].open();
      await vi.advanceTimersByTimeAsync(0);
      expect(Socket.instances[0].send).toHaveBeenCalledWith(
        JSON.stringify({ type: 'auth', token: 'jwt-1' })
      );
      client.stop();
    });

    it('keeps the static key in the URL query', () => {
      const client = new BashWebSocketClient({
        host: 'https://agent.test',
        callback: vi.fn(),
        apiKey: 'static',
      });
      client.start();
      expect(Socket.instances[0].url).toBe(
        'wss://agent.test/sockets/bash-events?session_api_key=static'
      );
      client.stop();
    });

    it('reports a refresh failure and closes the socket', async () => {
      const onError = vi.fn();
      const client = new BashWebSocketClient({
        host: 'https://agent.test',
        callback: vi.fn(),
        apiKeyProvider: () => {
          throw new Error('issuer down');
        },
        onError,
      });
      client.start();
      Socket.instances[0].open();
      await vi.advanceTimersByTimeAsync(0);
      expect(onError.mock.calls[0][0]).toBeInstanceOf(CredentialRefreshError);
      expect(Socket.instances[0].send).not.toHaveBeenCalled();
      client.stop();
    });
  });
});
