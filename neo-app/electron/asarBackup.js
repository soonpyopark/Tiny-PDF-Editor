import { app } from 'electron';
import fs from 'node:fs';
import path from 'node:path';

const BACKUP_DIR = '.asar-backup';
const BACKUP_NAME = 'app.asar.backup';

/** Keep a last-known-good copy so a missing app.asar can be restored on next launch. */
export function backupPackagedAppAsar() {
  if (!app.isPackaged) return;
  const source = path.join(process.resourcesPath, 'app.asar');
  try {
    if (!fs.existsSync(source)) return;
    const size = fs.statSync(source).size;
    if (size <= 0) return;
    const destDir = path.join(path.dirname(process.execPath), BACKUP_DIR);
    const dest = path.join(destDir, BACKUP_NAME);
    if (fs.existsSync(dest) && fs.statSync(dest).size === size) return;
    fs.mkdirSync(destDir, { recursive: true });
    fs.copyFileSync(source, dest);
  } catch (error) {
    console.warn('[asar-backup] failed to copy app.asar', error);
  }
}
