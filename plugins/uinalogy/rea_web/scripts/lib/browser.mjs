import { chromium } from 'playwright-core';
import { fail } from './common.mjs';

/** Starts installed Chrome or Edge, falling back to a Playwright-managed Chromium. */
export async function launchBrowser() {
  const attempts = [{ channel: 'chrome' }, { channel: 'msedge' }, {}];
  const errors = [];
  for (const options of attempts) {
    try {
      return await chromium.launch({ headless: true, ...options });
    } catch (error) {
      errors.push(`${options.channel ?? 'bundled chromium'}: ${error.message.split('\n')[0]}`);
    }
  }
  return fail(
    `no Chromium-based browser could be started.\n${errors.join('\n')}\nInstall one with: npx playwright-core install chromium`,
  );
}
