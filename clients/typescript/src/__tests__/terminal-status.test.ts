import { ConversationExecutionStatus, isTerminalStatus } from '../index';

describe('isTerminalStatus', () => {
  it('treats finished, error and stuck as the end of a run, like the SDK', () => {
    expect(isTerminalStatus(ConversationExecutionStatus.FINISHED)).toBe(true);
    expect(isTerminalStatus('error')).toBe(true);
    expect(isTerminalStatus('stuck')).toBe(true);
  });

  it('does not treat idle as the end of a run', () => {
    expect(isTerminalStatus(ConversationExecutionStatus.IDLE)).toBe(false);
  });

  it('does not treat statuses that wait for the caller or still run as terminal', () => {
    for (const status of ['running', 'paused', 'waiting_for_confirmation', 'deleting']) {
      expect(isTerminalStatus(status)).toBe(false);
    }
  });

  it('answers false for a missing or unknown status', () => {
    expect(isTerminalStatus(undefined)).toBe(false);
    expect(isTerminalStatus(null)).toBe(false);
    expect(isTerminalStatus('FINISHED')).toBe(false);
  });
});
