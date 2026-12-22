import { describe, expect, it } from 'vitest';
import { availableOutputQualities } from '@/lib/output-qualities';

describe('output quality options', () => {
  it.each([
    [1080, [1080, 720, 480]],
    [720, [720, 480]],
    [480, [480]],
    [479, []],
    [2160, [1080, 720, 480]],
  ])('does not offer an upscale for a %sp source', (height, expected) => {
    expect(availableOutputQualities(height)).toEqual(expected);
  });
});
