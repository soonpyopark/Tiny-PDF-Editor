import fs from 'node:fs';
import path from 'node:path';
import { documentPathKey } from './openDocuments.mjs';

export const RECENT_LIMIT = 12;

export function recentFileKey(filePath) {
  if (typeof filePath !== 'string' || !filePath) return '';
  return documentPathKey(path.resolve(filePath));
}

/** Resolve aliases only while browsing recent files, not on the document-open/save path. */
export function existingRecentFileKey(filePath) {
  if (!filePath) return '';
  try {
    return recentFileKey(fs.realpathSync.native(filePath));
  } catch {
    return fs.existsSync(filePath) ? recentFileKey(filePath) : '';
  }
}

/** Keep the newest spelling of each path and retain entries for different directories. */
export function uniqueRecentFiles(paths, key = recentFileKey) {
  const seen = new Set();
  const items = [];
  for (const filePath of paths) {
    const id = key(filePath);
    if (!id || seen.has(id)) continue;
    seen.add(id);
    items.push(filePath);
    if (items.length === RECENT_LIMIT) break;
  }
  return items;
}

export function removeRecentFile(paths, target) {
  const key = recentFileKey(target);
  const existingKey = existingRecentFileKey(target);
  return uniqueRecentFiles(paths.filter((filePath) => (
    recentFileKey(filePath) !== key &&
    (!existingKey || existingRecentFileKey(filePath) !== existingKey)
  )));
}
