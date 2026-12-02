/**
 * Register hwpxConvert module and run convertOne / mergeRun under Electron.
 * run: node node_modules/electron/cli.js scripts/smoke-hwpx-api.mjs
 */
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { app } from 'electron';
import { dispatchApi } from '../electron/api/registry.js';
import { register as registerHwpx } from '../electron/modules/hwpxConvert.js';

const here = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(here, '..');
const keepDir = path.join(root, '.cache', 'smoke-hwpx-api');
fs.mkdirSync(keepDir, { recursive: true });

app.on('window-all-closed', (event) => {
  event.preventDefault?.();
});

const ctx = {
  user: { id: 'local', loginId: 'local', displayName: 'local', role: 'super_admin' },
  token: 'local',
  clientIp: '127.0.0.1',
  windowId: 'smoke',
};

async function main() {
  app.setPath('userData', path.join(os.tmpdir(), 'tiny-neo-smoke-hwpx-api'));
  await app.whenReady();
  registerHwpx();

  const pdf = path.resolve(root, '..', 'test_gray.pdf');
  const mdPath = path.join(keepDir, 'sample.md');
  fs.writeFileSync(mdPath, '# API 스모크\n\n본문\n', 'utf8');

  const one = await dispatchApi(
    'hwpx.convertOne',
    { source: pdf, besideSource: false, folder: keepDir, overwrite: true },
    ctx,
  );
  if (!one?.path || !fs.existsSync(one.path)) throw new Error('convertOne failed');

  const mdOne = await dispatchApi(
    'hwpx.convertOne',
    { source: mdPath, besideSource: false, folder: keepDir, overwrite: true },
    ctx,
  );

  const merged = await dispatchApi(
    'hwpx.mergeRun',
    { paths: [pdf, mdPath], name: 'smoke-merge', folder: keepDir, overwrite: true },
    ctx,
  );
  if (!merged?.path || !fs.existsSync(merged.path)) throw new Error('mergeRun failed');

  const report = `OK convertOne=${path.basename(one.path)} md=${path.basename(mdOne.path)} merge=${path.basename(merged.path)}\n`;
  fs.writeFileSync(path.join(keepDir, 'ok.txt'), report, 'utf8');
  process.stdout.write(report);
  app.exit(0);
}

main().catch((err) => {
  const message = err instanceof Error ? err.stack || err.message : String(err);
  fs.writeFileSync(path.join(keepDir, 'error.txt'), message, 'utf8');
  process.stderr.write(`${message}\n`);
  app.exit(1);
});
