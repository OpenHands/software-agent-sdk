/**
 * This oracle owns `SecretRegistry`'s promise that a secret never reaches
 * output in cleartext, checked on the string `maskSecretsInOutput(text)`
 * returns, the record `getSecretsAsEnvVars(command)` returns, and the state
 * `serialize` writes. It owns `src/conversation/secret-registry.ts`.
 *
 * ```ts
 * registry.updateSecrets({ A: '123', B: '0123456' })
 * registry.maskSecretsInOutput('token=0123456') // → 'token=<secret-hidden>': no digit of either value survives
 * registry.updateSecrets({ K: 'sk-old' }); registry.getSecretsAsEnvVars('echo $K')
 * registry.updateSecrets({ K: 'sk-new' })
 * registry.maskSecretsInOutput('sk-old sk-new') // → '<secret-hidden> <secret-hidden>'
 * registry.getSecretsAsEnvVars('echo $monkey') // → { KEY: … } when KEY is registered: names match ignoring case
 * new SecretRegistry().deserialize(registry.serialize(true)) // → every static secret restored
 * ```
 *
 * Why does registering `'123'` before `'0123456'` matter? Masking replaces
 * one value at a time, so whichever value goes first decides what the later
 * ones can still find. Replace `'123'` first and `'0123456'` no longer occurs:
 * the output keeps `0` and `456`. The same happens when two occurrences of one
 * value share characters (`'000'` in `'0000'`).
 *
 * Three parts make this easy to get wrong. The cover is the set of characters
 * of the text that lie inside some occurrence of a known value, overlapping
 * occurrences included. The known values are each registered secret's current
 * value plus every value already exported for a key still registered; a value
 * that a shell has seen stays dangerous after the registry moves on. The
 * export match is a case-insensitive substring test of each key's name
 * against the command.
 *
 * The laws, each its own property below: the cover is hidden and nothing else
 * changes (the docstring: "It replaces all known secret values with
 * '<secret-hidden>'", `secret-registry.ts:203`, and the Python SDK this class
 * mirrors, `secret_registry.py:326`: "an overlapping shorter value cannot mask
 * half of a longer one and leave the rest in cleartext"); the known values
 * follow every update, refresh, export, remove and clear (`:223`: "in case
 * they weren't exported yet", and the class comment on "consistent masking even
 * when callable secrets fail"); export returns exactly the named keys with a
 * non-empty value (`findSecretsInText`, "case-insensitive matching", and the
 * test "should handle partial matches correctly"); `serialize()` hides every
 * value and `serialize(true)` round-trips through `deserialize`, except a
 * value equal to the redaction mark `**********`, which `deserialize` reads as
 * redacted (decision by Engel Nyst (GitHub enyst), 2026-12-06); and no call
 * throws, even when a callable does (test "should handle callable exceptions
 * gracefully"); and `keys`, `size` and `hasSecret` report the registered keys in
 * the order they were first added, while a callable source returns `null` when
 * its getter throws (decision by Engel Nyst (GitHub enyst), 2026-12-06). A caller who breaks the first two sees part or all of a token
 * in a log.
 *
 * The model computes the cover from the text and the known values alone, by
 * scanning every start position, and turns it into the shape the output must
 * have: the text outside the cover, character for character, with each covered
 * stretch replaced by one or more `<secret-hidden>`. One or more, because the
 * docs do not say whether two adjacent occurrences give one placeholder or two.
 * The dynamics histories use values that cannot overlap (`Q` and two digits,
 * never in filler), so each mask there has one exact answer. Callables read a
 * cell the history sets, so the model never depends on how often production
 * calls them.
 *
 * Limits: values that share characters with `<secret-hidden>` are outside the
 * overlap grammar, because a replacement can then create or split an
 * occurrence inside a placeholder, and nothing states what should happen.
 * Key names are ASCII, where
 * `toLowerCase` keeps length. `deserialize` into a registry that already holds
 * secrets is not exercised. A removed key's exported values are not owed
 * masking.
 */
import fc from 'fast-check';
import { oracleProperty, differs, pass, violation } from '@tanstack/oracles';
import type { Observation } from '@tanstack/oracles';
import { CallableSecretSource, SecretRegistry } from '../conversation/secret-registry';

const PLACEHOLDER = '<secret-hidden>';

// ---------------------------------------------------------------------------
// The cover: shared by the overlap model and the dynamics model.
// ---------------------------------------------------------------------------

/** Each character of `text` that lies inside an occurrence of a known value. */
function cover(text: string, known: ReadonlyArray<string>): Array<boolean> {
  const covered = Array.from({ length: text.length }, () => false);
  for (const value of known) {
    if (value === '') continue;
    for (let start = 0; start + value.length <= text.length; start++) {
      if (text.startsWith(value, start)) {
        for (let i = start; i < start + value.length; i++) covered[i] = true;
      }
    }
  }
  return covered;
}

/** The text outside the cover, as the kept stretches between hidden ones. */
type Shape = Array<{ keep: string } | { hide: true }>;

function shapeOf(text: string, known: ReadonlyArray<string>): Shape {
  const covered = cover(text, known);
  const shape: Shape = [];
  for (let i = 0; i < text.length; i++) {
    const last = shape[shape.length - 1];
    if (covered[i]) {
      if (!last || !('hide' in last)) shape.push({ hide: true });
    } else if (last && 'keep' in last) {
      last.keep += text[i];
    } else {
      shape.push({ keep: text[i] });
    }
  }
  return shape;
}

const escapeRe = (s: string) => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');

/** Whether `out` is the shape: kept text verbatim, each hidden stretch one or more placeholders. */
function fitsShape(out: string, shape: Shape): boolean {
  const pattern = shape
    .map((part) => ('keep' in part ? escapeRe(part.keep) : `(?:${escapeRe(PLACEHOLDER)})+`))
    .join('');
  return new RegExp(`^${pattern}$`).test(out);
}

/**
 * The exact output when the known values cannot overlap: reading left to
 * right, each occurrence of a known value becomes one placeholder, so two
 * adjacent occurrences give two.
 */
function maskedExactly(text: string, known: ReadonlyArray<string>): string {
  let out = '';
  let i = 0;
  while (i < text.length) {
    const hit = known.find((v) => v !== '' && text.startsWith(v, i));
    if (hit) {
      out += PLACEHOLDER;
      i += hit.length;
    } else {
      out += text[i];
      i += 1;
    }
  }
  return out;
}

// ---------------------------------------------------------------------------
// L1: overlapping values in a static registry.
// ---------------------------------------------------------------------------

type Digit = '0' | '1' | '2';
type OverlapHistory = {
  secrets: Array<{ chars: Array<Digit>; exported: boolean }>;
  texts: Array<Array<{ ref: number } | { filler: Array<'0' | '1' | 'x'> }>>;
};
type OverlapPlan = {
  secrets: Array<{ key: string; value: string; exported: boolean }>;
  texts: Array<string>;
};

const digit = fc.constantFrom<Digit>('0', '1', '2');
const overlapArbitrary: fc.Arbitrary<OverlapHistory> = fc.record({
  secrets: fc.array(
    fc.record({ chars: fc.array(digit, { minLength: 1, maxLength: 5 }), exported: fc.boolean() }),
    { minLength: 1, maxLength: 4 }
  ),
  texts: fc.array(
    fc.array(
      fc.oneof(
        fc.record({ ref: fc.nat({ max: 3 }) }),
        fc.record({
          filler: fc.array(fc.constantFrom<'0' | '1' | 'x'>('0', '1', 'x'), { maxLength: 2 }),
        })
      ),
      { minLength: 1, maxLength: 4 }
    ),
    { minLength: 1, maxLength: 3 }
  ),
});

/** Keys S0, S1, … in order; a text refers to a secret by index, wrapped to the registered ones. */
function resolveOverlap(history: OverlapHistory): OverlapPlan {
  const secrets = history.secrets.map((s, i) => ({
    key: `S${i}`,
    value: s.chars.join(''),
    exported: s.exported,
  }));
  const texts = history.texts.map((segments) =>
    segments
      .map((seg) => ('ref' in seg ? secrets[seg.ref % secrets.length].value : seg.filler.join('')))
      .join('')
  );
  return { secrets, texts };
}

oracleProperty({
  id: 'secret-registry.masking-cover',
  law: {
    statement:
      'For every registry of static secrets and every text, maskSecretsInOutput hides every character inside an occurrence of a registered value (overlapping occurrences included), keeps every other character in order, and writes each hidden stretch as one or more <secret-hidden>.',
    authority:
      'secret-registry.ts:203 "It replaces all known secret values with \'<secret-hidden>\'"; Python SDK secret_registry.py:326 (which this class mirrors, secret-registry.ts:6): "an overlapping shorter value cannot mask half of a longer one and leave the rest in cleartext".',
    limits:
      'Values are drawn from 0-2 and share no character with <secret-hidden>. Whether adjacent occurrences give one placeholder or several is left open.',
  },
  histories: {
    arbitrary: overlapArbitrary,
    runs: 100,
    fixedSeeds: [1],
    states: [
      'nested value registered shorter first',
      'self-overlapping occurrence',
      'disjoint values',
    ],
    constructed: [
      {
        name: 'nested, shorter first',
        enters: ['nested value registered shorter first'],
        build: (): OverlapHistory => ({
          secrets: [
            { chars: ['1', '2'], exported: false },
            { chars: ['0', '1', '2', '0'], exported: false },
          ],
          texts: [[{ filler: ['x'] }, { ref: 1 }, { filler: ['x'] }]],
        }),
      },
      {
        name: 'self-overlap',
        enters: ['self-overlapping occurrence'],
        build: (): OverlapHistory => ({
          secrets: [{ chars: ['0', '0', '0'], exported: true }],
          texts: [[{ filler: ['x'] }, { ref: 0 }, { filler: ['0'] }, { filler: ['x'] }]],
        }),
      },
      {
        name: 'disjoint',
        enters: ['disjoint values'],
        build: (): OverlapHistory => ({
          secrets: [
            { chars: ['1', '1'], exported: true },
            { chars: ['2', '2'], exported: false },
          ],
          texts: [[{ ref: 0 }, { filler: ['x'] }, { ref: 1 }, { ref: 0 }]],
        }),
      },
    ],
  },
  resolve: resolveOverlap,
  reached: (plan) => {
    const values = plan.secrets.map((s) => s.value);
    const states: Array<string> = [];
    const nested = plan.secrets.some((a, i) =>
      plan.secrets.some((b, j) => i < j && a.value !== b.value && b.value.includes(a.value))
    );
    if (nested) states.push('nested value registered shorter first');
    const selfOverlap = plan.texts.some((t) =>
      values.some((v) => {
        for (let i = 0; i < t.length; i++)
          if (t.startsWith(v, i) && t.indexOf(v, i + 1) > i && t.indexOf(v, i + 1) < i + v.length)
            return true;
        return false;
      })
    );
    if (selfOverlap) states.push('self-overlapping occurrence');
    const disjoint = values.every((a) =>
      values.every((b) => a === b || (!a.includes(b) && !b.includes(a)))
    );
    if (disjoint && !selfOverlap) states.push('disjoint values');
    return states;
  },
  // The known values are exactly the registered ones: every static value is current.
  model: (plan) =>
    plan.texts.map((text) =>
      shapeOf(
        text,
        plan.secrets.map((s) => s.value)
      )
    ),
  driver: (plan, observe) => {
    const registry = new SecretRegistry();
    for (const s of plan.secrets) registry.updateSecrets({ [s.key]: s.value });
    // Exporting moves a value into production's cache, which changes the masking order.
    for (const s of plan.secrets) if (s.exported) registry.getSecretsAsEnvVars(`echo $${s.key}`);
    for (const text of plan.texts)
      observe('mask', { text, out: registry.maskSecretsInOutput(text) });
  },
  check: (plan, observations, expected) => {
    const masks = observations.filter((o) => o.checkpoint === 'mask');
    const count = differs(
      'mask',
      'masking cover',
      masks.length,
      plan.texts.length,
      'one mask per text'
    );
    if (count) return count;
    for (let i = 0; i < masks.length; i++) {
      const { text, out } = masks[i].value as { text: string; out: string };
      if (!fitsShape(out, expected[i]))
        return violation(
          'mask',
          `masking ${JSON.stringify(text)} left the cover visible or changed other text`,
          'masking cover',
          {
            actual: out,
            expected: expected[i].map((p) => ('keep' in p ? p.keep : PLACEHOLDER)).join(''),
          }
        );
    }
    return pass;
  },
  calibrations: [
    {
      name: 'one secret digit left in cleartext',
      law: 'masking cover',
      history: { constructed: 'disjoint' },
      corrupt: (trace) =>
        trace.map((o) =>
          o.checkpoint === 'mask'
            ? {
                ...o,
                value: {
                  ...(o.value as object),
                  out: (o.value as { out: string }).out.replace(PLACEHOLDER, `${PLACEHOLDER}1`),
                },
              }
            : o
        ),
    },
  ],
  owns: ['src/conversation/secret-registry.ts'],
  work: { ratio: 1 },
});

// ---------------------------------------------------------------------------
// The dynamics grammar: updates, refreshes, exports, removes, clears, masks.
// Shared by L2 (known values), L3 (export) and L5 (no throw).
// ---------------------------------------------------------------------------

const KEYS = ['API_KEY', 'api', 'KEY', 'TOKEN', '__proto__'] as const;
type Key = (typeof KEYS)[number];
// Values cannot overlap one another or the filler: `Q`, then two digits.
const VALUES = ['Q10', 'Q11', 'Q12', 'Q20', 'Q21', 'Q22'] as const;
type Value = (typeof VALUES)[number];
const MAX_ACTIONS = 12;
const WORDS = ['MONKEY', 'tokenizer', 'echo', 'ApI'] as const;

type Action =
  | { kind: 'static'; key: Key; value: Value }
  | { kind: 'callable'; key: Key; value: Value }
  | { kind: 'refresh'; key: Key; value: Value }
  | { kind: 'fail'; key: Key; failing: boolean }
  | {
      kind: 'export';
      words: Array<{ key: Key; lower: boolean } | { word: (typeof WORDS)[number] }>;
    }
  | { kind: 'remove'; key: Key }
  | { kind: 'clear' }
  | { kind: 'mask'; parts: Array<{ value: Value } | { filler: ' ' | 'x' }> };
type DynHistory = { actions: Array<Action> };

const key = fc.constantFrom<Key>(...KEYS);
const value = fc.constantFrom<Value>(...VALUES);
const actionArbitrary: fc.Arbitrary<Action> = fc.oneof(
  fc.record({ kind: fc.constant('static' as const), key, value }),
  fc.record({ kind: fc.constant('callable' as const), key, value }),
  fc.record({ kind: fc.constant('refresh' as const), key, value }),
  fc.record({ kind: fc.constant('fail' as const), key, failing: fc.boolean() }),
  fc.record({
    kind: fc.constant('export' as const),
    words: fc.array(
      fc.oneof(
        fc.record({ key, lower: fc.boolean() }),
        fc.record({ word: fc.constantFrom<(typeof WORDS)[number]>(...WORDS) })
      ),
      { minLength: 1, maxLength: 3 }
    ),
  }),
  fc.record({ kind: fc.constant('remove' as const), key }),
  fc.record({ kind: fc.constant('clear' as const) }),
  fc.record({
    kind: fc.constant('mask' as const),
    parts: fc.array(
      fc.oneof(fc.record({ value }), fc.record({ filler: fc.constantFrom<' ' | 'x'>(' ', 'x') })),
      { minLength: 1, maxLength: 5 }
    ),
  })
);
const dynArbitrary: fc.Arbitrary<DynHistory> = fc.record({
  actions: fc.array(actionArbitrary, { minLength: 1, maxLength: MAX_ACTIONS }),
});

/** A plan step: the action with its command or text written out. */
type Step = Action & { command?: string; text?: string };
type DynPlan = Array<Step>;

function resolveDyn(history: DynHistory): DynPlan {
  return history.actions.map((a): Step => {
    if (a.kind === 'export')
      return {
        ...a,
        command: a.words
          .map((w) => ('word' in w ? w.word : `$${w.lower ? w.key.toLowerCase() : w.key}`))
          .join(' '),
      };
    if (a.kind === 'mask')
      return { ...a, text: a.parts.map((p) => ('value' in p ? p.value : p.filler)).join('') };
    return a;
  });
}

/** The registry's public state after a step, and what each callable source returns. */
type PublicState = {
  keys: Array<string>;
  size: number;
  has: Array<boolean>;
  sources: Array<[string, string | null]>;
};

/**
 * What each step owes: the env record for an export, the masked text for a
 * mask, and the public state after every step.
 */
type DynExpected = Array<{ env?: Array<[string, string]>; masked?: string; state?: PublicState }>;

/**
 * The model's state, by key: how the secret resolves now, and every value a
 * command has been given for it. A callable reads its cell, which `refresh`
 * and `fail` set whether or not the key is registered as a callable.
 */
function dynModel(plan: DynPlan): DynExpected {
  const registered = new Map<string, { kind: 'static'; value: string } | { kind: 'callable' }>();
  const cells = new Map<string, { value: string; failing: boolean }>();
  const exported = new Map<string, Set<string>>();
  const current = (k: string): string | null => {
    const source = registered.get(k);
    if (!source) return null;
    if (source.kind === 'static') return source.value || null;
    const cell = cells.get(k);
    return cell && !cell.failing && cell.value ? cell.value : null;
  };
  const callables = new Set<string>();
  const out: DynExpected = [];
  for (const step of plan) {
    if (step.kind === 'callable') callables.add(step.key);
    switch (step.kind) {
      case 'static':
        registered.set(step.key, { kind: 'static', value: step.value });
        out.push({});
        break;
      case 'callable':
        registered.set(step.key, { kind: 'callable' });
        cells.set(step.key, { value: step.value, failing: false });
        out.push({});
        break;
      case 'refresh':
        cells.set(step.key, { value: step.value, failing: cells.get(step.key)?.failing ?? false });
        out.push({});
        break;
      case 'fail':
        cells.set(step.key, { value: cells.get(step.key)?.value ?? '', failing: step.failing });
        out.push({});
        break;
      case 'export': {
        // L3: every registered key whose name occurs in the command, ignoring case, with a value.
        const command = step.command!.toLowerCase();
        const env: Array<[string, string]> = [];
        for (const k of registered.keys()) {
          const v = current(k);
          if (command.includes(k.toLowerCase()) && v) {
            env.push([k, v]);
            if (!exported.has(k)) exported.set(k, new Set());
            exported.get(k)!.add(v);
          }
        }
        out.push({ env: env.sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0)) });
        break;
      }
      case 'remove':
        registered.delete(step.key);
        exported.delete(step.key);
        out.push({});
        break;
      case 'clear':
        registered.clear();
        exported.clear();
        out.push({});
        break;
      case 'mask': {
        // L2: the current value of each registered secret, and every value exported for it.
        const known: Array<string> = [];
        for (const k of registered.keys()) {
          const v = current(k);
          if (v) known.push(v);
          for (const e of exported.get(k) ?? []) known.push(e);
        }
        out.push({ masked: maskedExactly(step.text!, known) });
        break;
      }
    }
    // L6: keys in the order they were first added (an update keeps the place, a
    // remove gives it up), size their count, hasSecret membership; a callable
    // source returns its getter's value, or null when the getter throws.
    const keys = [...registered.keys()];
    out[out.length - 1].state = {
      keys,
      size: keys.length,
      has: KEYS.map((k) => registered.has(k)),
      sources: [...callables].sort().map((k) => {
        const cell = cells.get(k)!;
        return [k, cell.failing ? null : cell.value];
      }),
    };
  }
  return out;
}

/** Runs the plan on a real registry; each step records what it returned, or what it threw. */
function dynDriver(plan: DynPlan, observe: (checkpoint: string, value: unknown) => void): void {
  const registry = new SecretRegistry();
  const cells = new Map<string, { value: string; failing: boolean }>();
  // A standalone source per callable key, sharing the registered getter's cell.
  const sources = new Map<string, CallableSecretSource>();
  const cellOf = (k: string) => {
    if (!cells.has(k)) cells.set(k, { value: '', failing: false });
    return cells.get(k)!;
  };
  plan.forEach((step, index) => {
    try {
      switch (step.kind) {
        case 'static':
          registry.updateSecrets(Object.fromEntries([[step.key, step.value]]));
          break;
        case 'callable': {
          const cell = cellOf(step.key);
          cell.value = step.value;
          cell.failing = false;
          const getter = () => {
            if (cell.failing) throw new Error('token service unavailable');
            return cell.value;
          };
          sources.set(step.key, new CallableSecretSource(getter));
          registry.updateSecrets(Object.fromEntries([[step.key, getter]]));
          break;
        }
        case 'refresh':
          cellOf(step.key).value = step.value;
          break;
        case 'fail':
          cellOf(step.key).failing = step.failing;
          break;
        case 'export': {
          const env = registry.getSecretsAsEnvVars(step.command!);
          // Own entries only: a key that lands on the prototype is not in the record.
          const entries = Object.entries(env).sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0));
          observe('env', { index, entries });
          break;
        }
        case 'remove':
          registry.removeSecret(step.key);
          break;
        case 'clear':
          registry.clearSecrets();
          break;
        case 'mask':
          observe('mask', { index, out: registry.maskSecretsInOutput(step.text!) });
          break;
      }
    } catch (error) {
      observe('error', { index, kind: step.kind, message: String(error) });
    }
    try {
      observe('state', {
        index,
        keys: registry.keys,
        size: registry.size,
        has: KEYS.map((k) => registry.hasSecret(k)),
        sources: [...sources.keys()].sort().map((k) => [k, sources.get(k)!.getValue()]),
      });
    } catch (error) {
      observe('error', { index, kind: 'state', message: String(error) });
    }
  });
}

type StateRule = { name: string; test: (plan: DynPlan) => boolean };

/** The step index of the first export of `k` with a value, or -1. */
const firstExport = (plan: DynPlan, k: string) =>
  plan.findIndex((s) => s.kind === 'export' && s.command!.toLowerCase().includes(k.toLowerCase()));

const DYN_STATES: Array<StateRule> = [
  {
    name: 'static value masked',
    test: (plan) =>
      plan.some(
        (s, i) =>
          s.kind === 'mask' &&
          plan.slice(0, i).some((p) => p.kind === 'static' && s.text!.includes(p.value))
      ),
  },
  {
    name: 'rotated after export',
    // A static update of a key whose earlier value a command was already given.
    test: (plan) =>
      plan.some(
        (s, i) =>
          s.kind === 'static' && firstExport(plan, s.key) > -1 && firstExport(plan, s.key) < i
      ),
  },
  {
    name: 'refreshed after export',
    test: (plan) =>
      plan.some(
        (s, i) =>
          s.kind === 'refresh' && firstExport(plan, s.key) > -1 && firstExport(plan, s.key) < i
      ),
  },
  {
    name: 'callable failing at mask',
    test: (plan) =>
      plan.some(
        (s, i) => s.kind === 'mask' && plan.slice(0, i).some((p) => p.kind === 'fail' && p.failing)
      ),
  },
  {
    name: 'prototype key exported',
    test: (plan) => plan.some((s) => s.kind === 'export' && s.command!.includes('__proto__')),
  },
  {
    name: 'name inside another name',
    test: (plan) => plan.some((s) => s.kind === 'export' && /monkey|api_key/i.test(s.command!)),
  },
  {
    name: 'old value masked after remove and re-add',
    test: (plan) =>
      plan.some(
        (s, i) =>
          (s.kind === 'remove' || s.kind === 'clear') &&
          firstExport(plan, 'TOKEN') > -1 &&
          firstExport(plan, 'TOKEN') < i &&
          plan.slice(i).some((p) => p.kind === 'mask')
      ),
  },
  {
    name: 'removed value masked',
    test: (plan) =>
      plan.some(
        (s, i) =>
          s.kind === 'remove' &&
          plan
            .slice(i + 1)
            .some(
              (m) =>
                m.kind === 'mask' &&
                plan
                  .slice(0, i)
                  .some((p) => p.kind === 'static' && p.key === s.key && m.text!.includes(p.value))
            )
      ),
  },
  {
    name: 'adjacent occurrences',
    test: (plan) =>
      plan.some(
        (s) =>
          s.kind === 'mask' &&
          s.parts.some((p, j) => 'value' in p && j > 0 && 'value' in s.parts[j - 1])
      ),
  },
  {
    name: 'export of a failing callable',
    test: (plan) =>
      plan.some(
        (s, i) =>
          s.kind === 'export' && plan.slice(0, i).some((p) => p.kind === 'fail' && p.failing)
      ),
  },
];

const dynReached = (plan: DynPlan) => DYN_STATES.filter((r) => r.test(plan)).map((r) => r.name);

/** The generated history's first actions, then `actions`, kept within the grammar's 12-action bound. */
const append = (base: DynHistory, ...actions: Array<Action>): DynHistory => ({
  actions: [...base.actions.slice(0, MAX_ACTIONS - actions.length), ...actions],
});

/** Constructed histories: each enters its state after whatever the generated history did. */
const dynConstructed = [
  {
    name: 'static masked',
    enters: ['static value masked'],
    build: (): DynHistory => ({
      actions: [
        { kind: 'static', key: 'TOKEN', value: 'Q10' },
        { kind: 'mask', parts: [{ filler: 'x' }, { value: 'Q10' }, { filler: ' ' }] },
      ],
    }),
  },
  {
    name: 'rotate after export',
    enters: ['rotated after export'],
    build: (base: DynHistory): DynHistory =>
      append(
        base,
        { kind: 'static', key: 'TOKEN', value: 'Q11' },
        { kind: 'export', words: [{ key: 'TOKEN', lower: false }] },
        { kind: 'static', key: 'TOKEN', value: 'Q12' },
        { kind: 'mask', parts: [{ value: 'Q11' }, { filler: ' ' }, { value: 'Q12' }] }
      ),
  },
  {
    name: 'refresh after export',
    enters: ['refreshed after export'],
    build: (base: DynHistory): DynHistory =>
      append(
        base,
        { kind: 'callable', key: 'API_KEY', value: 'Q20' },
        { kind: 'export', words: [{ key: 'API_KEY', lower: true }] },
        { kind: 'refresh', key: 'API_KEY', value: 'Q21' },
        { kind: 'export', words: [{ key: 'API_KEY', lower: false }] },
        { kind: 'refresh', key: 'API_KEY', value: 'Q22' },
        {
          kind: 'mask',
          parts: [
            { value: 'Q20' },
            { filler: ' ' },
            { value: 'Q21' },
            { filler: ' ' },
            { value: 'Q22' },
          ],
        }
      ),
  },
  {
    name: 'failing callable at mask',
    enters: ['callable failing at mask'],
    build: (base: DynHistory): DynHistory =>
      append(
        base,
        { kind: 'callable', key: 'KEY', value: 'Q20' },
        { kind: 'export', words: [{ key: 'KEY', lower: false }] },
        { kind: 'fail', key: 'KEY', failing: true },
        { kind: 'mask', parts: [{ value: 'Q20' }] }
      ),
  },
  {
    name: 'prototype key',
    enters: ['prototype key exported'],
    build: (base: DynHistory): DynHistory =>
      append(
        base,
        { kind: 'static', key: '__proto__', value: 'Q10' },
        { kind: 'export', words: [{ key: '__proto__', lower: false }] }
      ),
  },
  {
    name: 'substring names',
    enters: ['name inside another name'],
    build: (): DynHistory => ({
      actions: [
        { kind: 'static', key: 'KEY', value: 'Q10' },
        { kind: 'static', key: 'api', value: 'Q11' },
        { kind: 'export', words: [{ word: 'MONKEY' }, { key: 'API_KEY', lower: false }] },
      ],
    }),
  },
  {
    // A removed or cleared key owes its old exports nothing, so a re-added key masks only what it has.
    name: 'remove and re-add',
    enters: ['old value masked after remove and re-add'],
    build: (): DynHistory => ({
      actions: [
        { kind: 'static', key: 'TOKEN', value: 'Q10' },
        { kind: 'export', words: [{ key: 'TOKEN', lower: false }] },
        { kind: 'remove', key: 'TOKEN' },
        { kind: 'static', key: 'TOKEN', value: 'Q11' },
        { kind: 'mask', parts: [{ value: 'Q10' }, { filler: ' ' }, { value: 'Q11' }] },
      ],
    }),
  },
  {
    name: 'clear and re-add',
    enters: ['old value masked after remove and re-add'],
    build: (): DynHistory => ({
      actions: [
        { kind: 'static', key: 'TOKEN', value: 'Q10' },
        { kind: 'export', words: [{ key: 'TOKEN', lower: false }] },
        { kind: 'clear' },
        { kind: 'static', key: 'TOKEN', value: 'Q11' },
        { kind: 'mask', parts: [{ value: 'Q10' }, { filler: ' ' }, { value: 'Q11' }] },
      ],
    }),
  },
  {
    name: 'removed never exported',
    enters: ['removed value masked'],
    build: (): DynHistory => ({
      actions: [
        { kind: 'static', key: 'KEY', value: 'Q20' },
        { kind: 'remove', key: 'KEY' },
        { kind: 'mask', parts: [{ value: 'Q20' }] },
      ],
    }),
  },
  {
    name: 'adjacent',
    enters: ['adjacent occurrences', 'static value masked'],
    build: (): DynHistory => ({
      actions: [
        { kind: 'static', key: 'TOKEN', value: 'Q10' },
        { kind: 'static', key: 'KEY', value: 'Q11' },
        { kind: 'mask', parts: [{ value: 'Q10' }, { value: 'Q11' }, { value: 'Q10' }] },
      ],
    }),
  },
  {
    name: 'export failing callable',
    enters: ['export of a failing callable'],
    build: (): DynHistory => ({
      actions: [
        { kind: 'callable', key: 'KEY', value: 'Q21' },
        { kind: 'fail', key: 'KEY', failing: true },
        { kind: 'export', words: [{ key: 'KEY', lower: false }] },
        { kind: 'mask', parts: [{ value: 'Q21' }] },
      ],
    }),
  },
];

const dynHistories = {
  arbitrary: dynArbitrary,
  runs: 100,
  fixedSeeds: [1],
  states: DYN_STATES.map((s) => s.name),
  constructed: dynConstructed,
};

const atIndex = (observations: ReadonlyArray<Observation>, checkpoint: string) =>
  new Map(
    observations
      .filter((o) => o.checkpoint === checkpoint)
      .map((o) => [(o.value as { index: number }).index, o.value] as const)
  );

oracleProperty({
  id: 'secret-registry.known-values',
  law: {
    statement:
      'For every sequence of updates, refreshes, exports, removes and clears, maskSecretsInOutput hides the current value of every registered secret and every value already exported for a key still registered, and nothing else.',
    authority:
      'secret-registry.ts:223 "Also try to get fresh values from sources (in case they weren\'t exported yet)"; secret-registry.ts:81 "tracks the latest exported values to enable consistent masking even when callable secrets fail"; secret-registry.ts:203 "replaces all known secret values".',
    limits:
      'Values cannot overlap here (the masking-cover law owns overlap). A removed or cleared key owes no masking. deserialize is not part of these histories.',
  },
  histories: dynHistories,
  resolve: resolveDyn,
  reached: (plan) => dynReached(plan),
  model: (plan) => dynModel(plan),
  driver: dynDriver,
  check: (plan, observations, expected) => {
    const masks = atIndex(observations, 'mask');
    for (let i = 0; i < plan.length; i++) {
      if (plan[i].kind !== 'mask') continue;
      const got = masks.get(i) as { out: string } | undefined;
      if (!got) return violation('mask', `step ${i} recorded no mask`, 'known values');
      const verdict = differs(
        'mask',
        'known values',
        got.out,
        expected[i].masked,
        `masking ${JSON.stringify(plan[i].text)} at step ${i}`
      );
      if (verdict) return verdict;
    }
    return pass;
  },
  calibrations: [
    {
      name: 'mask returns the text unchanged',
      law: 'known values',
      history: { constructed: 'static masked' },
      corrupt: (trace, plan) =>
        trace.map((o) =>
          o.checkpoint === 'mask'
            ? {
                ...o,
                value: {
                  ...(o.value as object),
                  out: plan[(o.value as { index: number }).index].text,
                },
              }
            : o
        ),
    },
  ],
  owns: ['src/conversation/secret-registry.ts'],
  work: { ratio: 1 },
});

oracleProperty({
  id: 'secret-registry.export',
  law: {
    statement:
      'For every sequence of registry calls and every command, getSecretsAsEnvVars returns exactly the registered keys whose name occurs in the command ignoring case and whose current value is non-empty, each with that value.',
    authority:
      'secret-registry.ts findSecretsInText: "Uses case-insensitive matching"; getSecretsAsEnvVars: "Dictionary of environment variables to export (key -> value)"; test secret-registry.test.ts:90 "should handle partial matches correctly".',
    limits:
      'Key names are ASCII. Which values a command exports into the mask cache is owned by the known-values law.',
  },
  histories: dynHistories,
  resolve: resolveDyn,
  reached: (plan) => dynReached(plan),
  model: (plan) => dynModel(plan),
  driver: dynDriver,
  check: (plan, observations, expected) => {
    const envs = atIndex(observations, 'env');
    for (let i = 0; i < plan.length; i++) {
      if (plan[i].kind !== 'export') continue;
      const got = envs.get(i) as { entries: Array<[string, string]> } | undefined;
      if (!got) return violation('env', `step ${i} recorded no env`, 'export');
      const verdict = differs(
        'env',
        'export',
        got.entries,
        expected[i].env,
        `exporting for ${JSON.stringify(plan[i].command)} at step ${i}`
      );
      if (verdict) return verdict;
    }
    return pass;
  },
  calibrations: [
    {
      name: 'a named key left out',
      law: 'export',
      history: { constructed: 'substring names' },
      corrupt: (trace) =>
        trace.map((o) =>
          o.checkpoint === 'env'
            ? {
                ...o,
                value: {
                  ...(o.value as object),
                  entries: (o.value as { entries: Array<unknown> }).entries.slice(1),
                },
              }
            : o
        ),
    },
  ],
  owns: ['src/conversation/secret-registry.ts#SecretRegistry.getSecretsAsEnvVars'],
});

oracleProperty({
  id: 'secret-registry.no-throw',
  law: {
    statement:
      'For every sequence of registry calls, including callables that throw, every call returns without throwing.',
    authority:
      'secret-registry.test.ts:140 "should handle callable exceptions gracefully"; CallableSecretSource.getValue returns null when the getter throws.',
    limits: 'Only string keys and values, and callables that throw Error.',
  },
  histories: dynHistories,
  resolve: resolveDyn,
  reached: (plan) => dynReached(plan),
  model: () => [] as Array<never>,
  driver: dynDriver,
  check: (_plan, observations) => {
    const error = observations.find((o) => o.checkpoint === 'error');
    return error
      ? violation('error', `a call threw: ${JSON.stringify(error.value)}`, 'no throw')
      : pass;
  },
  calibrations: [
    {
      name: 'a call threw',
      law: 'no throw',
      history: { constructed: 'failing callable at mask' },
      corrupt: (trace) => [
        ...trace,
        { checkpoint: 'error', value: { index: 0, kind: 'mask', message: 'Error: boom' } },
      ],
    },
  ],
  owns: ['src/conversation/secret-registry.ts'],
  work: { ratio: 1 },
});

oracleProperty({
  id: 'secret-registry.public-state',
  law: {
    statement:
      "For every sequence of registry calls, keys lists the registered keys in the order each was first added (an update keeps its place; a removed key gives it up), size is their count, hasSecret(key) is membership, and a CallableSecretSource returns its getter's value, or null when the getter throws.",
    authority:
      'secret-registry.ts: size "Get the number of registered secrets", keys "Get all registered secret keys", hasSecret "True if the key is registered", CallableSecretSource.getValue returns null on a throw (test "should handle CallableSecretSource exceptions"); decision by Engel Nyst (GitHub enyst), 2026-12-06: these getters are owed a law, and keys keep insertion order.',
    limits: 'Keys come from a five-name set. Getters throw only Error.',
  },
  histories: dynHistories,
  resolve: resolveDyn,
  reached: (plan) => dynReached(plan),
  model: (plan) => dynModel(plan),
  driver: dynDriver,
  check: (plan, observations, expected) => {
    const states = atIndex(observations, 'state');
    for (let i = 0; i < plan.length; i++) {
      const got = states.get(i) as (PublicState & { index: number }) | undefined;
      if (!got) return violation('state', `step ${i} recorded no state`, 'public state');
      const actual: PublicState = {
        keys: got.keys,
        size: got.size,
        has: got.has,
        sources: got.sources,
      };
      const verdict = differs(
        'state',
        'public state',
        actual,
        expected[i].state,
        `public state after step ${i} (${plan[i].kind})`
      );
      if (verdict) return verdict;
    }
    return pass;
  },
  calibrations: [
    {
      name: 'keys in reverse order',
      law: 'public state',
      history: { constructed: 'adjacent' },
      corrupt: (trace) =>
        trace.map((o) =>
          o.checkpoint === 'state'
            ? {
                ...o,
                value: {
                  ...(o.value as PublicState),
                  keys: [...(o.value as PublicState).keys].reverse(),
                },
              }
            : o
        ),
    },
  ],
  owns: [
    'src/conversation/secret-registry.ts#SecretRegistry.size',
    'src/conversation/secret-registry.ts#SecretRegistry.keys',
    'src/conversation/secret-registry.ts#SecretRegistry.hasSecret',
    'src/conversation/secret-registry.ts#CallableSecretSource.getValue',
  ],
});

// ---------------------------------------------------------------------------
// L4: serialize and deserialize.
// ---------------------------------------------------------------------------

type SerialHistory = { secrets: Array<{ key: string; value: string; callable: boolean }> };
const serialArbitrary: fc.Arbitrary<SerialHistory> = fc.record({
  secrets: fc.uniqueArray(
    fc.record({
      key: fc.constantFrom('A', 'B', 'TOKEN', '__proto__'),
      value: fc.string({ unit: 'binary', maxLength: 12 }),
      callable: fc.boolean(),
    }),
    { selector: (s) => s.key, maxLength: 4 }
  ),
});

/** A serialized state as sorted entries: own keys only, so `__proto__` counts like any key. */
type Entries = Array<[string, string | null]>;
type SerialExpected = { redacted: Entries; exposed: Entries; restored: Entries };

const sorted = (entries: Entries): Entries =>
  [...entries].sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0));
/** Own entries, with any value that is not a string or null named by its type, so it stays data. */
const entriesOf = (record: Record<string, unknown>): Entries =>
  sorted(
    Object.entries(record).map(([k, v]) => [
      k,
      typeof v === 'string' || v === null ? v : `<${typeof v}>`,
    ])
  );

oracleProperty({
  id: 'secret-registry.serialize',
  law: {
    statement:
      'For every set of secrets, serialize() maps each static secret to ********** and each callable to null, serialize(true) maps each static secret to its value, and a fresh registry that deserializes serialize(true) serializes (true) back to every static secret with its value, except a value equal to **********, which is not restored.',
    authority:
      'secret-registry.ts serialize: "Callable secrets cannot be serialized and will be omitted. Secret values are redacted by default"; deserialize: "Restore secrets from serialized state. Only static secrets can be restored."' +
      '; decision by Engel Nyst (GitHub enyst), 2026-12-06: a value equal to the redaction mark ********** is read as redacted and not restored, so a redacted dump never overwrites real secrets.',
    limits:
      'A static secret whose value is exactly ********** does not survive the round trip. deserialize into a registry that already holds secrets is not exercised.',
  },
  histories: {
    arbitrary: serialArbitrary,
    runs: 100,
    fixedSeeds: [1],
    states: [
      'callable serialized',
      'value equal to the redaction mark',
      'prototype key serialized',
    ],
    measured: ['empty value'],
    constructed: [
      {
        name: 'callable and static',
        enters: ['callable serialized'],
        build: (): SerialHistory => ({
          secrets: [
            { key: 'A', value: 'v', callable: true },
            { key: 'B', value: 'w', callable: false },
          ],
        }),
      },
      {
        name: 'prototype key',
        enters: ['prototype key serialized'],
        build: (): SerialHistory => ({
          secrets: [{ key: '__proto__', value: 'pv', callable: false }],
        }),
      },
      {
        name: 'redaction mark',
        enters: ['value equal to the redaction mark'],
        build: (): SerialHistory => ({
          secrets: [{ key: 'TOKEN', value: '**********', callable: false }],
        }),
      },
    ],
  },
  reached: (plan) => [
    ...(plan.secrets.some((s) => s.callable) ? ['callable serialized'] : []),
    ...(plan.secrets.some((s) => !s.callable && s.value === '**********')
      ? ['value equal to the redaction mark']
      : []),
    ...(plan.secrets.some((s) => !s.callable && s.value === '') ? ['empty value'] : []),
    ...(plan.secrets.some((s) => s.key === '__proto__') ? ['prototype key serialized'] : []),
  ],
  model: (plan): SerialExpected => ({
    redacted: sorted(plan.secrets.map((s) => [s.key, s.callable ? null : '**********'])),
    exposed: sorted(plan.secrets.map((s) => [s.key, s.callable ? null : s.value])),
    // The redaction mark reads as redacted, so a secret with that value is not restored.
    restored: sorted(
      plan.secrets
        .filter((s) => !s.callable && s.value !== '**********')
        .map((s) => [s.key, s.value])
    ),
  }),
  driver: (plan, observe) => {
    try {
      const registry = new SecretRegistry();
      for (const s of plan.secrets)
        registry.updateSecrets(Object.fromEntries([[s.key, s.callable ? () => s.value : s.value]]));
      observe('redacted', entriesOf(registry.serialize()));
      const exposed = registry.serialize(true);
      observe('exposed', entriesOf(exposed));
      const fresh = new SecretRegistry();
      fresh.deserialize(exposed);
      observe('restored', entriesOf(fresh.serialize(true)));
    } catch (error) {
      observe('error', String(error));
    }
  },
  check: (_plan, observations, expected) => {
    const get = (c: string) => observations.find((o) => o.checkpoint === c)?.value;
    const error = get('error');
    if (error !== undefined)
      return violation('error', `a call threw: ${String(error)}`, 'serialize');
    return (
      differs('redacted', 'serialize', get('redacted'), expected.redacted) ??
      differs('exposed', 'serialize', get('exposed'), expected.exposed) ??
      differs('restored', 'serialize', get('restored'), expected.restored) ??
      pass
    );
  },
  calibrations: [
    {
      name: 'a value exposed by serialize()',
      law: 'serialize',
      history: { constructed: 'callable and static' },
      corrupt: (trace) =>
        trace.map((o) =>
          o.checkpoint === 'redacted'
            ? { ...o, value: (o.value as Entries).map(([k, v]) => [k, k === 'B' ? 'w' : v]) }
            : o
        ),
    },
  ],
  owns: [
    'src/conversation/secret-registry.ts#SecretRegistry.serialize',
    'src/conversation/secret-registry.ts#SecretRegistry.deserialize',
  ],
});
