export const MAX_TEXT_PREVIEW_BYTES = 128 * 1024;

export function canPreviewText(mime: string | null): boolean {
  if (!mime) return false;
  const media = mime.split(";", 1)[0].trim().toLowerCase();
  return /^text\/[a-z0-9.+-]+$/.test(media) ||
    /^application\/(?:[a-z0-9.+-]+\+)?(?:json|xml|yaml|javascript|x-ndjson)$/.test(media);
}

export function decodeTextPreview(dataUrl: string): string | null {
  // The existing file read API supplies base64. Never create an iframe or
  // network request for a data URL, including HTML and SVG file contents.
  const comma = dataUrl.indexOf(",");
  if (comma < 0 || !dataUrl.slice(0, comma).endsWith(";base64") ||
      !dataUrl.startsWith("data:") || dataUrl.length - comma - 1 > 4 * Math.ceil(MAX_TEXT_PREVIEW_BYTES / 3)) return null;
  try {
    const source = atob(dataUrl.slice(comma + 1));
    if (source.length > MAX_TEXT_PREVIEW_BYTES || source.includes("\0")) return null;
    return new TextDecoder("utf-8", { fatal: true }).decode(Uint8Array.from(source, char => char.charCodeAt(0)));
  } catch {
    return null;
  }
}

const LOG_PREFIX = /^(\d{4}-\d{2}-\d{2}[ T][\d:,.]+)\s+(DEBUG|INFO|WARNING|WARN|ERROR|CRITICAL|FATAL)\s+(.*)$/;
export function splitLogLine(line: string) {
  const match = LOG_PREFIX.exec(line);
  return match ? { date: match[1], level: match[2], message: match[3] } : { date: "", level: "", message: line };
}
