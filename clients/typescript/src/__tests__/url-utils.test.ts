import { trimTrailingSlashes } from '../client/url-utils';
import { AgentServerClient } from '../clients';

describe('trimTrailingSlashes', () => {
  it('removes every trailing slash and nothing else', () => {
    expect(trimTrailingSlashes('http://host:8000///')).toBe('http://host:8000');
    expect(trimTrailingSlashes('http://host/a/b/')).toBe('http://host/a/b');
    expect(trimTrailingSlashes('http://host//a')).toBe('http://host//a');
  });

  it('handles empty and slash-only input', () => {
    expect(trimTrailingSlashes('')).toBe('');
    expect(trimTrailingSlashes('////')).toBe('');
  });

  it('stays fast on long runs of slashes', () => {
    const slashes = '/'.repeat(200_000);
    const start = performance.now();
    expect(trimTrailingSlashes(`a${slashes}b`)).toBe(`a${slashes}b`);
    expect(trimTrailingSlashes(`a${slashes}`)).toBe('a');
    expect(performance.now() - start).toBeLessThan(1000);
  });

  it('is applied to the host given to clients', () => {
    const client = new AgentServerClient({ host: 'http://localhost:8000//', apiKey: 'k' });
    expect(client.host).toBe('http://localhost:8000');
  });
});
