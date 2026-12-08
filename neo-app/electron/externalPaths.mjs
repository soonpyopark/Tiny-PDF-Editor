import fs from 'node:fs';
import path from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';

function pathKey(fullPath) {
  return process.platform === 'win32' ? fullPath.toLowerCase() : fullPath;
}

function candidatePathsFromArgv(argv, cwd, skipPaths) {
  const seen = new Set(skipPaths.map((item) => pathKey(path.resolve(cwd, item))));
  const paths = [];
  for (const raw of argv.slice(1)) {
    const arg = String(raw ?? '').trim();
    if (!arg || arg.startsWith('--') || (arg.startsWith('-') && arg.length <= 3)) continue;
    const fullPath = path.resolve(cwd, arg);
    const key = pathKey(fullPath);
    if (seen.has(key)) continue;
    seen.add(key);
    paths.push(fullPath);
  }
  return paths;
}

/**
 * Collect Explorer, command-line and print-watcher files in argument order.
 * Give late attachments time to appear even when some files already exist.
 */
export async function resolveExternalPaths(argv, cwd = process.cwd(), {
  skipPaths = [],
  waitMs = 2000,
  stepMs = 100,
} = {}) {
  const candidates = candidatePathsFromArgv(argv, cwd, skipPaths);
  const pending = new Set(candidates);
  const found = new Set();
  const deadline = Date.now() + Math.max(0, waitMs);

  while (pending.size) {
    for (const file of pending) {
      try {
        if (fs.statSync(file).isFile()) found.add(file);
        pending.delete(file);
      } catch {
        // Leave missing paths pending until the attachment deadline.
      }
    }
    const remaining = deadline - Date.now();
    if (!pending.size || remaining <= 0) break;
    await delay(Math.min(Math.max(50, stepMs), remaining));
  }

  return candidates.filter((file) => found.has(file));
}
