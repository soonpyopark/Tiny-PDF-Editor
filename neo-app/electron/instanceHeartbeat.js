/**
 * 단일 인스턴스 락을 잡은 프로세스가 응답하지 않을 때(좀비),
 * 아이콘을 다시 눌러도 조용히 끝나는 문제를 줄인다.
 *
 * 주 프로세스가 userData 에 heartbeat 를 주기적으로 쓰고,
 * 두 번째 실행이 락을 못 얻으면 heartbeat 가 오래됐거나 PID 가 없으면
 * 좀비로 보고 종료 후 relaunch 한다.
 */
import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import { app } from 'electron';

const FILE_NAME = 'instance-heartbeat.json';
/** heartbeat 가 이보다 오래되면 응답 불능으로 본다. */
const STALE_MS = 12_000;
const INTERVAL_MS = 3_000;

/** @type {ReturnType<typeof setInterval> | null} */
let timer = null;

function filePath() {
  return path.join(app.getPath('userData'), FILE_NAME);
}

/** @returns {{ pid: number, at: number } | null} */
function readHeartbeat() {
  try {
    const raw = JSON.parse(fs.readFileSync(filePath(), 'utf8'));
    const pid = Number(raw?.pid);
    const at = Number(raw?.at);
    if (!Number.isFinite(pid) || pid <= 0 || !Number.isFinite(at)) return null;
    return { pid, at };
  } catch {
    return null;
  }
}

function writeHeartbeat() {
  try {
    fs.mkdirSync(app.getPath('userData'), { recursive: true });
    fs.writeFileSync(filePath(), JSON.stringify({ pid: process.pid, at: Date.now() }), 'utf8');
  } catch {
    /* ignore */
  }
}

/** @param {number} pid */
function pidAlive(pid) {
  if (!pid || pid === process.pid) return false;
  try {
    process.kill(pid, 0);
    return true;
  } catch {
    return false;
  }
}

/** @param {number} pid */
function killPid(pid) {
  if (!pid || pid === process.pid) return;
  try {
    if (process.platform === 'win32') {
      spawnSync('taskkill', ['/PID', String(pid), '/T', '/F'], {
        windowsHide: true,
        stdio: 'ignore',
      });
    } else {
      process.kill(pid, 'SIGTERM');
    }
  } catch {
    /* ignore */
  }
}

export function startInstanceHeartbeat() {
  writeHeartbeat();
  if (timer) return;
  timer = setInterval(writeHeartbeat, INTERVAL_MS);
  if (typeof timer.unref === 'function') timer.unref();
}

export function stopInstanceHeartbeat() {
  if (timer) clearInterval(timer);
  timer = null;
  try {
    const current = readHeartbeat();
    if (current?.pid === process.pid) fs.rmSync(filePath(), { force: true });
  } catch {
    /* ignore */
  }
}

/** 주 인스턴스가 살아 있고 heartbeat 가 신선한지. */
export function peerHeartbeatFresh() {
  const beat = readHeartbeat();
  if (!beat) return false;
  return pidAlive(beat.pid) && Date.now() - beat.at <= STALE_MS;
}

/**
 * 락을 못 얻었을 때: 주 프로세스가 살아 있고 heartbeat 가 신선하면 false,
 * 좀비/유령이면 정리하고 true(재실행 권장).
 * heartbeat 가 없으면(기동 전이거나 유령 락) 호출측이 충분히 기다린 뒤 true 를 받는다.
 * @param {{ missingHeartbeatMeansStale?: boolean }} [opts]
 */
export function reclaimStaleInstanceLock(opts = {}) {
  const beat = readHeartbeat();
  if (!beat) {
    return Boolean(opts.missingHeartbeatMeansStale);
  }
  const age = Date.now() - beat.at;
  const alive = pidAlive(beat.pid);
  if (alive && age <= STALE_MS) return false;
  if (alive) killPid(beat.pid);
  try {
    fs.rmSync(filePath(), { force: true });
  } catch {
    /* ignore */
  }
  return true;
}
