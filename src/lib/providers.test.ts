import { existsSync, readdirSync } from 'fs';
import { join } from 'path';
import { describe, expect, it } from 'vitest';
import { PROVIDERS, providerBadge, providerLabel } from './providers';

describe('provider registry', () => {
  it('has unique ids and slugs', () => {
    expect(new Set(PROVIDERS.map((p) => p.id)).size).toBe(PROVIDERS.length);
    expect(new Set(PROVIDERS.map((p) => p.slug)).size).toBe(PROVIDERS.length);
  });

  it('covers every provider that has family data', () => {
    const familiesDir = join(process.cwd(), 'data', 'families');
    if (!existsSync(familiesDir)) return; // stub data in CI
    const onDisk = readdirSync(familiesDir, { withFileTypes: true })
      .filter((d) => d.isDirectory())
      .map((d) => d.name);
    const known = new Set(PROVIDERS.map((p) => p.id));
    expect(onDisk.filter((id) => !known.has(id))).toEqual([]);
  });

  it('falls back sensibly for unknown providers', () => {
    expect(providerLabel('newcloud')).toBe('NEWCLOUD');
    expect(providerBadge('newcloud')).toBe('bg-gray-100 text-gray-700');
  });
});
