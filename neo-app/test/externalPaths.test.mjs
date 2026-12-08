import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { resolveExternalPaths } from '../electron/externalPaths.mjs';

function tempDir(t) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'neo-ext-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return dir;
}

test('external paths keep order and skip flags, directories, launcher and duplicate paths', async (t) => {
  const dir = tempDir(t);
  const first = path.join(dir, '첫 문서.pdf');
  const second = path.join(dir, 'second.pdf');
  const launcher = path.join(dir, 'app.exe');
  for (const file of [first, second, launcher]) fs.writeFileSync(file, '');
  const found = await resolveExternalPaths(
    [launcher, launcher, '--foo', '첫 문서.pdf', dir, second, '-v', first],
    dir,
    { skipPaths: [launcher], waitMs: 0 },
  );
  assert.deepEqual(found, [first, second]);
});

test('one-file print or browser attachment launch waits for a late file', async (t) => {
  const dir = tempDir(t);
  const late = path.join(dir, 'late.pdf');
  setTimeout(() => fs.writeFileSync(late, ''), 100);
  const found = await resolveExternalPaths(['app.exe', late], dir, { waitMs: 1500, stepMs: 50 });
  assert.deepEqual(found, [late]);
});

test('external batch retains late files even if some files already exist', async (t) => {
  const dir = tempDir(t);
  const late = path.join(dir, 'late.pdf');
  const existing = path.join(dir, 'existing.pdf');
  const later = path.join(dir, 'later.pdf');
  fs.writeFileSync(existing, '');
  setTimeout(() => fs.writeFileSync(late, ''), 100);
  setTimeout(() => fs.writeFileSync(later, ''), 200);
  const found = await resolveExternalPaths(['app.exe', late, existing, later], dir, { waitMs: 1500, stepMs: 50 });
  assert.deepEqual(found, [late, existing, later]);
});

test('external batch returns available files if an attachment never arrives', async (t) => {
  const dir = tempDir(t);
  const existing = path.join(dir, 'existing.pdf');
  fs.writeFileSync(existing, '');
  const found = await resolveExternalPaths(['app.exe', 'missing.pdf', existing], dir, { waitMs: 20 });
  assert.deepEqual(found, [existing]);
});
