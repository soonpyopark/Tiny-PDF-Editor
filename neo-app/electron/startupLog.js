/**
 * 회사 PC 등에서 아이콘을 눌러도 창이 안 뜨고 작업 관리자에도 안 남을 때
 * 원인을 남기기 위한 기동 로그. Roaming 이 느려도 쓰이도록 LocalAppData 에 둔다.
 */
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

function logPath() {
  const local =
    String(process.env.LOCALAPPDATA || '').trim() ||
    path.join(os.homedir(), 'AppData', 'Local');
  return path.join(local, 'Tiny PDF Editor - NEO', 'startup.log');
}

/** @param {string} message */
export function startupLog(message) {
  const line = `${new Date().toISOString()} pid=${process.pid} ${message}\n`;
  try {
    const file = logPath();
    fs.mkdirSync(path.dirname(file), { recursive: true });
    fs.appendFileSync(file, line, 'utf8');
  } catch {
    /* 로그 실패가 기동을 막으면 안 된다 */
  }
}

export function startupLogPath() {
  return logPath();
}
