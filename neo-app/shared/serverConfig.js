/**
 * Local web server helpers (127.0.0.1 only).
 */
import fs from 'node:fs';
import net from 'node:net';
import path from 'node:path';

/** Preferred → preferred+N 으로 비어 있는 포트를 찾을 때 시도 횟수. */
export const PORT_SEARCH_ATTEMPTS = 40;

/** @param {unknown} value */
export function parsePort(value) {
  const port = Number.parseInt(String(value ?? '').trim(), 10);
  return Number.isInteger(port) && port >= 1024 && port <= 65535 ? port : null;
}

/**
 * host:port 에 잠깐 listen 해 봐서 비어 있는지 확인한다.
 * @param {string} host
 * @param {number} port
 */
export function canListen(host, port) {
  return new Promise((resolve) => {
    const tester = net.createServer();
    tester.once('error', () => resolve(false));
    tester.once('listening', () => {
      tester.close(() => resolve(true));
    });
    tester.listen(port, host);
  });
}

/**
 * preferred 부터 순서대로 비어 있는 TCP 포트를 고른다.
 * @param {string} host
 * @param {number} preferred
 * @param {{ maxAttempts?: number }} [options]
 * @returns {Promise<number>}
 */
export async function findFreePort(host, preferred, options = {}) {
  const maxAttempts = options.maxAttempts ?? PORT_SEARCH_ATTEMPTS;
  const start = Number(preferred);
  if (!Number.isInteger(start) || start < 1024 || start > 65535) {
    const err = new Error(`유효하지 않은 포트입니다: ${preferred}`);
    err.code = 'EADDRINUSE';
    throw err;
  }
  for (let i = 0; i < maxAttempts; i += 1) {
    const port = start + i;
    if (port > 65535) break;
    if (await canListen(host, port)) return port;
  }
  const err = new Error(
    `사용 가능한 포트를 찾지 못했습니다. (${start}–${Math.min(65535, start + maxAttempts - 1)})`,
  );
  err.code = 'EADDRINUSE';
  throw err;
}

/**
 * 실제로 연 포트를 적어 두는 파일 (dev:stop 이 읽는다).
 * @param {string} projectRoot
 */
export function runtimePortPath(projectRoot) {
  return path.join(projectRoot, '.cache', 'runtime-port.json');
}

/**
 * @param {string} filePath
 * @returns {number | null}
 */
export function readRuntimePort(filePath) {
  try {
    const raw = JSON.parse(fs.readFileSync(filePath, 'utf8'));
    return parsePort(raw?.port);
  } catch {
    return null;
  }
}

/**
 * @param {string} filePath
 * @param {number} port
 * @param {{ pid?: number }} [meta]
 */
export function writeRuntimePort(filePath, port, meta = {}) {
  fs.mkdirSync(path.dirname(filePath), { recursive: true });
  fs.writeFileSync(
    filePath,
    JSON.stringify(
      {
        port,
        pid: meta.pid ?? process.pid,
        updatedAt: new Date().toISOString(),
      },
      null,
      2,
    ),
    'utf8',
  );
}

/** @param {string} filePath */
export function clearRuntimePort(filePath) {
  try {
    fs.unlinkSync(filePath);
  } catch {
    /* ignore */
  }
}
