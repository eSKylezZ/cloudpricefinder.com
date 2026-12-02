import { describe, expect, it } from 'vitest';
import { escapeHtml } from './html';

describe('escapeHtml', () => {
  it('escapes markup and quote characters', () => {
    expect(escapeHtml(`<img src=x onerror="alert('1')">&`)).toBe(
      '&lt;img src=x onerror=&quot;alert(&#39;1&#39;)&quot;&gt;&amp;',
    );
  });

  it('leaves ordinary instance names untouched', () => {
    expect(escapeHtml('m7i.xlarge')).toBe('m7i.xlarge');
    expect(escapeHtml('Standard_D2s_v5')).toBe('Standard_D2s_v5');
  });

  it('handles null, undefined and numbers', () => {
    expect(escapeHtml(null)).toBe('');
    expect(escapeHtml(undefined)).toBe('');
    expect(escapeHtml(4)).toBe('4');
  });
});
