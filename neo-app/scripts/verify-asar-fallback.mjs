/**
 * Guard: missing app.asar must not fail silently.
 * Run: node scripts/verify-asar-fallback.mjs
 */
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const root = join(dirname(fileURLToPath(import.meta.url)), '..');
const read = (rel) => readFileSync(join(root, rel), 'utf8');

const pkg = JSON.parse(read('package.json'));
const fallbackMain = read('resources/asar-fallback/main.js');
const fallbackPkg = JSON.parse(read('resources/asar-fallback/package.json'));
const backup = read('electron/asarBackup.js');
const main = read('main.js');

assert.equal(fallbackPkg.main, 'main.js');
assert.match(fallbackMain, /app\.asar/);
assert.match(fallbackMain, /showErrorBox/);
assert.match(fallbackMain, /app\.asar\.backup/);
assert.match(fallbackMain, /relaunch/);
assert.match(backup, /backupPackagedAppAsar/);
assert.match(backup, /app\.asar\.backup/);
assert.match(main, /backupPackagedAppAsar\(\)/);

const extra = pkg.build?.extraResources ?? [];
assert.ok(
  extra.some((item) => item.from === 'resources/asar-fallback' && item.to === 'app'),
  'packaged builds must ship resources/app fallback',
);

console.log('verify-asar-fallback: ok');
