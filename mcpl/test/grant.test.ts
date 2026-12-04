/**
 * Unit tests for MCPL 0.5 capability grant enforcement, policy validation,
 * wildcard matching, and fail-closed feature-set derivation (src/grant.ts).
 */

import { test } from 'node:test';
import assert from 'node:assert/strict';

import {
  CAPABILITY_PATHS,
  CapabilityGrant,
  deriveFeatureSet,
  isCapabilityPath,
  isValidCapabilityPattern,
  patternsOverlap,
  validatePolicy,
  type CapabilityPath,
  type XFeatureSet,
} from '../src/grant.js';

// ── CapabilityGrant matching & immutability ──

test('CapabilityGrant.EMPTY denies every capability in the closed vocabulary', () => {
  for (const path of CAPABILITY_PATHS) {
    assert.equal(CapabilityGrant.EMPTY.has(path), false, `EMPTY must deny ${path}`);
  }
  assert.equal(Object.isFrozen(CapabilityGrant.EMPTY.list), true);
});

test('CapabilityGrant matches exact paths and single-segment wildcards without prefix-widening', () => {
  const g = new CapabilityGrant(['tools', 'channels.*', 'contextHooks.beforeInference.inject.*']);

  assert.equal(g.has('tools'), true);
  assert.equal(g.has('pushEvents'), false);

  // Depth-2 wildcard matches all channels.* leaves
  assert.equal(g.has('channels.register'), true);
  assert.equal(g.has('channels.lifecycle'), true);
  assert.equal(g.has('channels.incoming'), true);
  assert.equal(g.has('channels.publish'), true);

  // Depth-4 wildcard matches all inject.* leaves, not sibling observe
  assert.equal(g.has('contextHooks.beforeInference.inject.system'), true);
  assert.equal(g.has('contextHooks.beforeInference.inject.beforeUser'), true);
  assert.equal(g.has('contextHooks.beforeInference.inject.afterUser'), true);
  assert.equal(g.has('contextHooks.beforeInference.observe'), false);

  // Shorter parent prefix MUST NOT imply descendants
  const prefixOnly = new CapabilityGrant(['channels', 'inferenceRequest', 'contextHooks.beforeInference']);
  assert.equal(prefixOnly.has('channels.incoming'), false);
  assert.equal(prefixOnly.has('inferenceRequest'), true);
  assert.equal(prefixOnly.has('inferenceRequest.streaming'), false);
  assert.equal(prefixOnly.has('contextHooks.beforeInference.observe'), false);

  // Single-segment '*' only matches depth-1 paths, never deeper paths
  const star = new CapabilityGrant(['*']);
  assert.equal(star.has('tools'), true);
  assert.equal(star.has('pushEvents'), true);
  assert.equal(star.has('channels.incoming'), false);
  assert.equal(star.has('inferenceRequest.streaming'), false);
});

test('CapabilityGrant.has fails closed on non-vocabulary or malformed runtime paths', () => {
  const star = new CapabilityGrant(['*', '*.*', '*.*.*', '*.*.*.*']);
  assert.equal(star.has('' as CapabilityPath), false);
  assert.equal(star.has('notInVocab' as CapabilityPath), false);
  assert.equal(star.has('channels.nonexistent' as CapabilityPath), false);
  assert.equal(star.has('channels.' as CapabilityPath), false);
  assert.equal(isCapabilityPath('channels.incoming'), true);
  assert.equal(isCapabilityPath('channels.*'), false);
  assert.equal(isCapabilityPath(123), false);
});

test('CapabilityGrant entries are runtime-immutable against caller mutation', () => {
  const source = ['tools'];
  const grant = new CapabilityGrant(source);
  source.push('channels.incoming');
  assert.equal(grant.has('channels.incoming'), false);

  assert.equal(Object.isFrozen(grant.list), true);
  assert.throws(() => {
    (grant.list as string[]).push('*');
  }, TypeError);
  assert.equal(grant.has('pushEvents'), false);
});

test('CapabilityGrant.intersect strictly narrows and never widens', () => {
  const wide = new CapabilityGrant(['tools', 'channels.*', 'contextHooks.beforeInference.inject.*']);
  const narrow = new CapabilityGrant(['channels.register', 'channels.incoming', 'pushEvents']);
  const both = wide.intersect(narrow);

  assert.equal(both.has('channels.register'), true);
  assert.equal(both.has('channels.incoming'), true);
  assert.equal(both.has('channels.lifecycle'), false);
  assert.equal(both.has('tools'), false);
  assert.equal(both.has('pushEvents'), false);

  // Intersecting EMPTY with anything stays EMPTY
  const emptyInter = CapabilityGrant.EMPTY.intersect(wide);
  for (const path of CAPABILITY_PATHS) {
    assert.equal(emptyInter.has(path), false);
  }
});

// ── Pattern validation & overlap detection ──

test('isValidCapabilityPattern rejects malformed patterns and accepts valid segment patterns', () => {
  for (const good of ['tools', '*', 'channels.*', 'channels.incoming', 'contextHooks.*.inject.system', 'a_b.c-d']) {
    assert.equal(isValidCapabilityPattern(good), true, `expected valid: ${good}`);
  }
  for (const bad of [
    '',
    '.',
    '..',
    '.tools',
    'tools.',
    'channels..incoming',
    '**',
    'channels.**',
    'chan*',
    'tools ',
    ' tools',
    'tools\n',
    '123invalid',
    null,
    42,
  ]) {
    assert.equal(isValidCapabilityPattern(bad), false, `expected invalid: ${JSON.stringify(bad)}`);
  }
});

test('patternsOverlap detects exact, wildcard-to-concrete, and wildcard-to-wildcard overlaps', () => {
  assert.equal(patternsOverlap('tools', 'tools'), true);
  assert.equal(patternsOverlap('channels.*', 'channels.incoming'), true);
  assert.equal(patternsOverlap('channels.incoming', 'channels.*'), true);
  assert.equal(patternsOverlap('*', 'tools'), true);
  assert.equal(
    patternsOverlap('contextHooks.beforeInference.inject.*', 'contextHooks.*.inject.system'),
    true,
  );

  // Disjoint depth or disjoint concrete segments do NOT overlap
  assert.equal(patternsOverlap('channels.*', 'tools'), false);
  assert.equal(patternsOverlap('channels.register', 'channels.incoming'), false);
  assert.equal(patternsOverlap('*', 'channels.incoming'), false);
  assert.equal(patternsOverlap('channels.*', 'inferenceRequest.*'), false);
});

// ── validatePolicy (§5.4 fail-closed checks) ──

test('validatePolicy accepts well-formed non-overlapping policies', () => {
  const empty = validatePolicy(undefined);
  assert.equal(empty.malformed, undefined);
  assert.deepEqual(empty.effectiveCapabilities, []);

  const ok = validatePolicy({
    effectiveCapabilities: ['tools', 'channels.register'],
    deniedCapabilities: ['channels.incoming', 'pushEvents'],
    enabled: ['x.read'],
    disabled: ['x.post'],
  });
  assert.equal(ok.malformed, undefined);
  assert.deepEqual(ok.effectiveCapabilities, ['tools', 'channels.register']);
  assert.deepEqual(ok.deniedCapabilities, ['channels.incoming', 'pushEvents']);
});

test('validatePolicy rejects exact and wildcard contradictions between effective and denied', () => {
  const cases: Array<{ effective: string[]; denied: string[]; label: string }> = [
    { effective: ['tools'], denied: ['tools'], label: 'exact match' },
    { effective: ['channels.*'], denied: ['channels.incoming'], label: 'wildcard effective vs concrete denied' },
    { effective: ['channels.incoming'], denied: ['channels.*'], label: 'concrete effective vs wildcard denied' },
    {
      effective: ['contextHooks.beforeInference.inject.*'],
      denied: ['contextHooks.*.inject.system'],
      label: 'wildcard vs wildcard overlap',
    },
    { effective: ['*'], denied: ['tools'], label: 'top-level wildcard vs concrete' },
  ];

  for (const c of cases) {
    const v = validatePolicy({
      effectiveCapabilities: c.effective,
      deniedCapabilities: c.denied,
    });
    assert.ok(v.malformed, `expected malformed for ${c.label}`);
  }
});

test('validatePolicy rejects non-object params, wrong field types, and malformed patterns', () => {
  for (const badParams of [null, [], 'tools', 42]) {
    const v = validatePolicy(badParams as never);
    assert.ok(v.malformed, `expected malformed for params=${JSON.stringify(badParams)}`);
  }

  assert.ok(validatePolicy({ effectiveCapabilities: 'tools' }).malformed);
  assert.ok(validatePolicy({ effectiveCapabilities: ['tools', 123] }).malformed);
  assert.ok(validatePolicy({ deniedCapabilities: [null] }).malformed);
  assert.ok(validatePolicy({ enabled: 'x.read' }).malformed);
  assert.ok(validatePolicy({ disabled: [true] }).malformed);

  // Malformed patterns in effectiveCapabilities or deniedCapabilities
  assert.ok(validatePolicy({ effectiveCapabilities: [''] }).malformed);
  assert.ok(validatePolicy({ effectiveCapabilities: ['channels..incoming'] }).malformed);
  assert.ok(validatePolicy({ effectiveCapabilities: ['channels.'] }).malformed);
  assert.ok(validatePolicy({ effectiveCapabilities: ['**'] }).malformed);
  assert.ok(validatePolicy({ deniedCapabilities: ['tools '] }).malformed);
});

// ── deriveFeatureSet (§6.4 fail-closed derivation) ──

test('deriveFeatureSet fails closed on absent, empty, unknown, or ungranted uses', () => {
  const fullGrant = new CapabilityGrant([...CAPABILITY_PATHS]);

  // Valid set with all required capabilities granted
  const validSet: XFeatureSet = {
    name: 'x.notifications',
    description: 'live channel updates',
    uses: ['channels.register', 'channels.lifecycle', 'channels.incoming'],
  };
  assert.deepEqual(deriveFeatureSet(validSet, fullGrant), { enabled: true });

  // Missing capabilities (deduplicated)
  const dupSet: XFeatureSet = {
    name: 'x.dup',
    description: 'duplicate uses',
    uses: ['channels.incoming', 'channels.incoming', 'tools'],
  };
  assert.deepEqual(deriveFeatureSet(dupSet, new CapabilityGrant(['tools'])), {
    enabled: false,
    reason: 'capability_denied',
    missingCapabilities: ['channels.incoming'],
  });

  // Invalid uses: empty, missing, unknown, wildcard in uses, null set
  for (const bad of [
    null as unknown as XFeatureSet,
    { name: 'a', description: 'd', uses: [] },
    { name: 'b', description: 'd', uses: undefined as unknown as string[] },
    { name: 'c', description: 'd', uses: ['unknown.cap'] },
    { name: 'd', description: 'd', uses: ['channels.*'] }, // wildcard is NOT a closed capability path
    { name: 'e', description: 'd', uses: ['tools', 'notReal'] },
  ]) {
    assert.deepEqual(deriveFeatureSet(bad, fullGrant), { enabled: false, reason: 'invalid_uses' });
  }
});
