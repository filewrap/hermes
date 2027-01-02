import { existsSync, readFileSync } from 'node:fs';
import { resolve } from 'node:path';

export const DEFAULT_VIEWPORTS = {
  desktop: '1440x900',
  tablet: '834x1112',
  mobile: '390x844',
};

export function fail(message, code = 1) {
  console.error(`error: ${message}`);
  process.exit(code);
}

export function parseSize(value, label) {
  const match = /^(\d{2,5})x(\d{2,5})$/.exec(String(value).trim());
  if (!match) fail(`${label} must look like 1440x900, got "${value}"`);
  return { width: Number(match[1]), height: Number(match[2]) };
}

/** Turns "desktop,mobile" plus per-name size overrides into [{ name, width, height }]. */
export function resolveViewports(list, overrides = {}) {
  const names = String(list)
    .split(',')
    .map((name) => name.trim())
    .filter(Boolean);
  if (names.length === 0) fail('--viewports needs at least one of: desktop, tablet, mobile');
  return names.map((name) => {
    if (!(name in DEFAULT_VIEWPORTS)) {
      fail(`unknown viewport "${name}". Use desktop, tablet, or mobile.`);
    }
    return { name, ...parseSize(overrides[name] ?? DEFAULT_VIEWPORTS[name], `--${name}`) };
  });
}

export function parseHttpUrl(value, label = 'URL') {
  let url;
  try {
    url = new URL(value);
  } catch {
    fail(`${label} is not a valid URL: "${value}". Include the scheme, for example https://example.com`);
  }
  if (url.protocol !== 'http:' && url.protocol !== 'https:') {
    fail(`${label} must start with http:// or https://`);
  }
  return url;
}

function readKeyFromEnvFile(file) {
  if (!existsSync(file)) return null;
  for (const line of readFileSync(file, 'utf8').split(/\r?\n/)) {
    const match = /^\s*(?:export\s+)?CONTEXT_DEV_API_KEY\s*=\s*(.*?)\s*$/.exec(line);
    if (match) {
      const value = match[1].replace(/^(['"])(.*)\1$/, '$2');
      if (value) return value;
    }
  }
  return null;
}

/**
 * Finds the Context.dev key without ever printing it.
 * Order: CONTEXT_DEV_API_KEY, --env-file, then .rea/.env, .env.local, .env in the working directory.
 */
export function loadApiKey(envFile) {
  const fromEnv = process.env.CONTEXT_DEV_API_KEY?.trim();
  if (fromEnv) return { key: fromEnv, source: 'CONTEXT_DEV_API_KEY environment variable' };
  if (envFile && !existsSync(envFile)) fail(`--env-file not found: ${envFile}`);
  const candidates = envFile ? [envFile] : ['.rea/.env', '.env.local', '.env'];
  for (const candidate of candidates) {
    const key = readKeyFromEnvFile(resolve(candidate));
    if (key) return { key, source: candidate };
  }
  return null;
}

export function pngSize(buffer) {
  const signature = '89504e470d0a1a0a';
  if (buffer.length < 24 || buffer.subarray(0, 8).toString('hex') !== signature) return null;
  return { width: buffer.readUInt32BE(16), height: buffer.readUInt32BE(20) };
}

export function formatBytes(bytes) {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}
