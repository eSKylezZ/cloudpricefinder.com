/**
 * Escape a value for safe interpolation into HTML text or a quoted attribute.
 *
 * Use this for any data-derived string that goes into an `innerHTML` template:
 * URL query params (e.g. /compare?items=...) and values that originate from
 * third-party pricing APIs (instance names, GPU models, region names).
 */
export function escapeHtml(value: unknown): string {
  return String(value ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}
