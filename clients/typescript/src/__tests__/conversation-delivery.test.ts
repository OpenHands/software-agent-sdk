import type { IConversation } from '../conversation/base';
import { LocalConversation } from '../conversation/local-conversation';
import type { ILLM } from '../llm/base';
import type { AgentBase } from '../types/base';
import type { IWorkspace } from '../workspace/base';

describe('sendMessage delivery on the public conversation type', () => {
  const local = (): IConversation =>
    new LocalConversation({} as AgentBase, {} as IWorkspace, { llm: {} as ILLM });

  it('steers on the in-process loop and refuses what it cannot do', async () => {
    const conversation = local();

    await expect(conversation.sendMessage('hi', { delivery: 'steer' })).resolves.toBeUndefined();
    await expect(conversation.sendMessage('later', { delivery: 'queue' })).rejects.toThrow(
      'supports only delivery "steer"'
    );
    await expect(conversation.sendMessage('now', { delivery: 'interrupt' })).rejects.toThrow(
      'not "interrupt"'
    );
  });
});
