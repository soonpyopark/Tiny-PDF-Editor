import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import {
  existingRecentFileKey,
  RECENT_LIMIT,
  removeRecentFile,
  uniqueRecentFiles,
} from '../electron/recentFiles.mjs';

test('duplicate path spellings keep the newest entry; matching basenames in other folders stay', () => {
  const dir = path.resolve('test-fixtures');
  const canonical = path.join(dir, 'report.pdf');
  const newest = `${dir}${path.sep}.${path.sep}report.pdf`;
  const different = path.join(dir, 'archive', 'report.pdf');
  const extra = process.platform === 'win32' ? [canonical.toUpperCase().replaceAll('\\', '/')] : [];
  assert.deepEqual(uniqueRecentFiles([newest, different, canonical, ...extra]), [newest, different]);
  assert.deepEqual(removeRecentFile([newest, different, canonical, ...extra], canonical), [different]);
});

test('compaction applies the limit after skipping duplicate entries', () => {
  const files = Array.from({ length: RECENT_LIMIT + 1 }, (_, index) => path.resolve(`report-${index}.pdf`));
  assert.deepEqual(uniqueRecentFiles([files[0], ...files]), files.slice(0, RECENT_LIMIT));
});

test('reading an existing history collapses linked paths and skips missing entries', (t) => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'neo-recent-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const actualDir = path.join(root, 'actual');
  const aliasDir = path.join(root, 'alias');
  fs.mkdirSync(actualDir);
  fs.symlinkSync(actualDir, aliasDir, process.platform === 'win32' ? 'junction' : 'dir');
  const actual = path.join(actualDir, 'report.pdf');
  const alias = path.join(aliasDir, 'report.pdf');
  const different = path.join(root, 'report.pdf');
  const missing = path.join(root, 'missing.pdf');
  for (const file of [actual, different]) fs.writeFileSync(file, '');
  assert.deepEqual(uniqueRecentFiles([alias, missing, actual, different], existingRecentFileKey), [alias, different]);
  assert.deepEqual(removeRecentFile([alias, actual, different], actual), [different]);
  assert.ok(fs.existsSync(actual));
  assert.ok(fs.existsSync(different));
});
