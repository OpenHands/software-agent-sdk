import { ConversationClient } from '../client/conversation-client';
import type { BoardChange, BoardTask } from '../clients';

const host = 'https://agent.example';
const member = '19c9b569-9905-4ddd-8ce3-ae0adbc3b393';
const root = '53a0f3d3-c08e-461f-9bb9-2d65f57d683f';
const path = '/api/conversations/' + member + '/task-board';
const task: BoardTask = {
  id: 'parse',
  title: 'Parse events',
  role: 'backend',
  version: 2,
  owner: root,
  status: 'in_progress',
  blocked: null,
  commit: null,
  depends_on: [],
  parallel_group: null,
};

describe('shared task board', () => {
  it('discovers the root without specifying a board and accepts an explicit scope', async () => {
    const urls: string[] = [];
    const client = new ConversationClient({
      host,
      fetch: async (url, init) => {
        urls.push(url);
        expect(init.method).toBe('GET');
        return Response.json({ root_id: root, tasks: [task] });
      },
    });
    const board = await client.getTaskBoard(member);
    expect(board.tasks[0].owner).toBe(root);
    await client.getTaskBoard(member, board.root_id);
    expect(urls).toEqual([host + path, host + path + '?root_id=' + root]);
  });

  it('sends a conditional claim once and surfaces the winner on conflict', async () => {
    const change: BoardChange = { op: 'claim', id: 'parse', version: 1, role: 'qa' };
    let attempts = 0;
    const client = new ConversationClient({
      host,
      fetch: async (url, init) => {
        attempts++;
        expect(url).toBe(host + path + '?root_id=' + root);
        expect(init.method).toBe('POST');
        expect(JSON.parse(String(init.body))).toEqual(change);
        return Response.json({ applied: false, task, conflict: 'stale' });
      },
    });
    const result = await client.changeTaskBoard(member, root, change);
    expect(result.applied).toBe(false);
    expect(result.task.owner).toBe(root);
    expect(result.conflict).toBe('stale');
    expect(attempts).toBe(1);
  });

  it('propagates an out-of-tree response instead of returning an empty board', async () => {
    const client = new ConversationClient({
      host,
      fetch: async () => Response.json({ detail: 'Task board not found' }, { status: 404 }),
    });
    await expect(client.getTaskBoard(member, root)).rejects.toMatchObject({ status: 404 });
  });
});
