import {
  CloudClient,
  ConversationClient,
  ConversationTagsNotAppliedError,
  type ConversationTagPatch,
} from '../clients';

const originalFetch = global.fetch;

const json = (body: unknown) =>
  new Response(JSON.stringify(body), { headers: { 'content-type': 'application/json' } });

interface Call {
  method: string;
  url: string;
  headers: Record<string, string>;
  body?: unknown;
}

function recordFetch(respond: (call: Call) => Response): Call[] {
  const calls: Call[] = [];
  global.fetch = vi.fn(async (url: string, init: RequestInit) => {
    const call: Call = {
      method: init.method ?? 'GET',
      url,
      headers: init.headers as Record<string, string>,
      body: typeof init.body === 'string' ? JSON.parse(init.body) : undefined,
    };
    calls.push(call);
    return respond(call);
  }) as unknown as typeof fetch;
  return calls;
}

/** An Agent Server 1.68.0 conversation: PATCH `tags` replaces the whole map. */
function nativeServer(tags: Record<string, string>, keep: Record<string, string> = {}) {
  const stored = { tags: { ...tags } };
  const calls = recordFetch((call) => {
    if (call.method === 'PATCH') {
      const requested = (call.body as { tags: Record<string, string> }).tags;
      stored.tags = { ...requested, ...keep };
      return json({ success: true });
    }
    return json({ id: 'c1', tags: { ...stored.tags } });
  });
  return { stored, calls };
}

afterEach(() => {
  global.fetch = originalFetch;
});

it('rejects an undefined tag value before either client sends a request', async () => {
  const calls = recordFetch(() => json({ id: 'c1', tags: { team: 'core' } }));
  const patch = { team: undefined } as unknown as ConversationTagPatch;
  const clients = [
    new CloudClient({ host: 'https://app.example.test' }),
    new ConversationClient({ host: 'http://127.0.0.1:8010' }),
  ];

  for (const client of clients) {
    await expect(client.updateConversationTags('c1', patch)).rejects.toBeInstanceOf(TypeError);
  }
  expect(calls).toHaveLength(0);
});

describe('CloudClient.updateConversationTags', () => {
  const cloud = () =>
    new CloudClient({ host: 'https://app.example.test', apiKey: 'cloud-key', orgId: 'org-1' });

  it('sends only edited keys to the bound org and returns the stored conversation', async () => {
    const calls = recordFetch(() =>
      json({ id: 'c1', tags: { team: 'core', acpserver: 'claude', other: 'kept' } })
    );
    const patch: ConversationTagPatch = { team: 'core', stale: null };

    const result = await cloud().updateConversationTags('c1', patch);

    expect(result.tags).toEqual({ team: 'core', acpserver: 'claude', other: 'kept' });
    expect(calls).toHaveLength(1);
    expect(calls[0]).toMatchObject({
      method: 'PATCH',
      url: 'https://app.example.test/api/v1/app-conversations/c1',
      headers: { Authorization: 'Bearer cloud-key', 'X-Org-Id': 'org-1' },
      body: { tags: { team: 'core', stale: null } },
    });
  });

  it('rejects a success response whose tags do not show the edit', async () => {
    recordFetch(() => json({ id: 'c1', tags: { stale: 'still-here' } }));

    const error = await cloud()
      .updateConversationTags('c1', { team: 'core', stale: null })
      .catch((e: unknown) => e);

    expect(error).toBeInstanceOf(ConversationTagsNotAppliedError);
    expect((error as ConversationTagsNotAppliedError).keys).toEqual(['team', 'stale']);
  });
});

describe('ConversationClient.updateConversationTags', () => {
  const native = () => new ConversationClient({ host: 'http://127.0.0.1:8010', apiKey: 'k' });

  it('merges the edit into fresh tags, writes the full map and returns the read-back', async () => {
    const { stored, calls } = nativeServer({ keep: 'a', change: 'old', constructor: 'x' });

    const result = await native().updateConversationTags('c1', {
      change: 'new',
      constructor: null,
      added: 'y',
    });

    expect(calls.map((c) => c.method)).toEqual(['GET', 'PATCH', 'GET']);
    expect(calls[1].body).toEqual({ tags: { keep: 'a', change: 'new', added: 'y' } });
    expect(result.tags).toEqual(stored.tags);
  });

  it('returns the fresh read for an empty patch without writing', async () => {
    const { calls } = nativeServer({ keep: 'a' });

    const result = await native().updateConversationTags('c1', {});

    expect(calls.map((c) => c.method)).toEqual(['GET']);
    expect(result.tags).toEqual({ keep: 'a' });
  });

  it('reports server-owned Projects tags it could not change', async () => {
    nativeServer({ project: 'p1', turn: 'asking', label: 'a' }, { project: 'p1', turn: 'asking' });

    const error = await native()
      .updateConversationTags('c1', { turn: null, label: 'b' })
      .catch((e: unknown) => e);

    expect(error).toBeInstanceOf(ConversationTagsNotAppliedError);
    expect((error as ConversationTagsNotAppliedError).keys).toEqual(['turn']);
    expect((error as ConversationTagsNotAppliedError).tags).toEqual({
      project: 'p1',
      turn: 'asking',
      label: 'b',
    });
  });
});
