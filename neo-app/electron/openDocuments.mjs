import path from 'node:path';

/** Match paths without accessing the filesystem (the file may be on a NAS or have been replaced). */
export function documentPathKey(value, platform = process.platform) {
  if (typeof value !== 'string' || !value) return '';
  const windows = platform === 'win32';
  const paths = windows ? path.win32 : path.posix;
  if (!paths.isAbsolute(value)) return '';
  const normalized = paths.normalize(value);
  return windows ? normalized.toLowerCase() : normalized;
}

export class OpenDocuments {
  #windows = new Map();

  #entry(windowId, tabKey) {
    let tabs = this.#windows.get(windowId);
    if (!tabs) this.#windows.set(windowId, (tabs = new Map()));
    let entry = tabs.get(tabKey);
    if (!entry) tabs.set(tabKey, (entry = { path: '', alias: '', pending: '' }));
    return entry;
  }

  find(filePath, exceptWindowId, exceptTabKey) {
    const key = documentPathKey(filePath);
    if (!key) return null;
    for (const [windowId, tabs] of this.#windows) {
      for (const [tabKey, entry] of tabs) {
        if (windowId === exceptWindowId && tabKey === exceptTabKey) continue;
        if (entry.path === key || entry.alias === key || entry.pending === key) return { windowId, tabKey };
      }
    }
    return null;
  }

  reserve(windowId, tabKey, filePath) {
    const match = this.find(filePath, windowId, tabKey);
    if (match) return match;
    const key = documentPathKey(filePath);
    if (key) this.#entry(windowId, tabKey).pending = key;
    return null;
  }

  setPath(windowId, tabKey, filePath) {
    const key = documentPathKey(filePath);
    const entry = this.#windows.get(windowId)?.get(tabKey) ?? (key ? this.#entry(windowId, tabKey) : null);
    if (!entry) return;
    if (entry.path !== key) entry.alias = '';
    entry.path = key;
    if (!entry.path && !entry.pending) this.forgetTab(windowId, tabKey);
  }

  finish(windowId, tabKey, requestedPath, openedPath) {
    const entry = this.#windows.get(windowId)?.get(tabKey);
    const key = documentPathKey(requestedPath);
    if (!entry || !key || entry.pending !== key) return;
    entry.pending = '';
    if (typeof openedPath === 'string') {
      entry.path = documentPathKey(openedPath);
      // The engine reports a resolved path, which can differ from the path picked by the user.
      entry.alias = entry.path ? key : '';
    }
    if (!entry.path) this.forgetTab(windowId, tabKey);
  }

  forgetTab(windowId, tabKey) {
    const tabs = this.#windows.get(windowId);
    tabs?.delete(tabKey);
    if (!tabs?.size) this.forgetWindow(windowId);
  }

  forgetWindow(windowId) {
    this.#windows.delete(windowId);
  }
}
