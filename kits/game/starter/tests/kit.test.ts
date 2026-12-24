import { expect, test } from 'vitest';
import { frameSeconds } from '../src/kit/loop';
import { seeded } from '../src/kit/random';
import { recall, remember } from '../src/kit/save';

test('the same seed gives the same play', () => {
  const [a, b] = [seeded(7), seeded(7)];
  const rolls = Array.from({ length: 50 }, () => a.between(2, 5));
  expect(rolls).toEqual(Array.from({ length: 50 }, () => b.between(2, 5)));
  expect(Math.min(...rolls)).toBeGreaterThanOrEqual(2);
  expect(Math.max(...rolls)).toBeLessThan(5);
});

test('a long gap does not make things jump', () => {
  expect(frameSeconds(0, 16)).toBeCloseTo(0.016);
  expect(frameSeconds(0, 60000)).toBe(0.05);
});

test('saving never breaks the game, even without storage', () => {
  remember('best', 3);
  expect(recall('best', 0)).toBeTypeOf('number');
});
