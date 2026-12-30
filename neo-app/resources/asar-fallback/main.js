'use strict'

/**
 * Loaded only when resources/app.asar is missing.
 * Electron searches app.asar first, then this resources/app folder.
 */
const { app, dialog } = require('electron')
const fs = require('node:fs')
const path = require('node:path')

const APP_NAME = 'Tiny PDF Editor - NEO'
const BACKUP_PATH = path.join(path.dirname(process.execPath), '.asar-backup', 'app.asar.backup')

function restoreAppAsar() {
  const asarPath = path.join(process.resourcesPath, 'app.asar')
  if (fs.existsSync(asarPath) && fs.statSync(asarPath).size > 0) return true
  try {
    if (!fs.existsSync(BACKUP_PATH) || fs.statSync(BACKUP_PATH).size <= 0) return false
    fs.copyFileSync(BACKUP_PATH, asarPath)
    return fs.existsSync(asarPath) && fs.statSync(asarPath).size > 0
  } catch {
    return false
  }
}

app.whenReady().then(() => {
  if (restoreAppAsar()) {
    app.relaunch()
    app.exit(0)
    return
  }

  dialog.showErrorBox(
    `${APP_NAME} 시작 실패`,
    [
      '프로그램 파일(resources\\app.asar)이 없습니다.',
      '백신 격리나 설치 손상으로 빠졌을 수 있습니다.',
      '',
      'Windows 보안의 보호 기록에서 해당 파일을 복원하거나,',
      '최신 설치 파일로 다시 설치해 주세요.',
      '문서와 설정 데이터는 다시 설치해도 유지됩니다.'
    ].join('\n')
  )
  app.exit(1)
})
