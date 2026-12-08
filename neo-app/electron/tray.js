/**
 * System tray — close-to-tray + right-click menu.
 *
 *   About
 *   Update
 *   Exit
 */
import { Menu, Tray, dialog, nativeImage, shell } from 'electron';
import fs from 'node:fs';
import { APP_NAME, APP_VERSION, UPDATE_REPO, formatAppBuildStamp } from '../shared/constants.js';
import { resolveUpdateKind, versionLabel } from '../shared/updateCheck.js';
import { fetchLatestRelease } from './updateService.js';

/**
 * @param {{
 *   resolveIconPath: () => string | undefined,
 *   getMainWindow: () => import('electron').BrowserWindow | null,
 *   focusMainWindow: () => void,
 *   quitApp: () => void,
 * }} options
 */
export function createTrayController(options) {
  /** @type {import('electron').Tray | null} */
  let tray = null;
  let checkingUpdate = false;

  function resolveTrayIcon() {
    const iconPath = options.resolveIconPath();
    if (iconPath && fs.existsSync(iconPath)) {
      const image = nativeImage.createFromPath(iconPath);
      if (!image.isEmpty()) {
        return image.resize({ width: 16, height: 16, quality: 'best' });
      }
    }
    return nativeImage.createEmpty();
  }

  function buildMenu() {
    return Menu.buildFromTemplate([
      {
        label: 'About',
        click: () => {
          void showAboutFromTray();
        },
      },
      {
        label: checkingUpdate ? 'Update 확인 중…' : 'Update',
        enabled: !checkingUpdate,
        click: () => void checkUpdateFromTray().catch((err) => console.warn('[tray] update:', err)),
      },
      {
        label: 'Exit',
        click: () => {
          options.quitApp();
        },
      },
    ]);
  }

  function updateMenu() {
    if (!tray || tray.isDestroyed()) return;
    tray.setContextMenu(buildMenu());
  }

  async function showAboutFromTray() {
    const win = options.getMainWindow();
    const iconPath = options.resolveIconPath();
    const icon = iconPath && fs.existsSync(iconPath) ? nativeImage.createFromPath(iconPath) : undefined;
    const box = {
      type: 'info',
      title: APP_NAME,
      message: APP_NAME,
      detail: `버전: v${APP_VERSION}\n빌드: ${formatAppBuildStamp()}\n라이선스: AGPL-3.0`,
      buttons: ['확인'],
      defaultId: 0,
      cancelId: 0,
      noLink: true,
      ...(icon && !icon.isEmpty() ? { icon } : {}),
    };
    if (win && !win.isDestroyed()) await dialog.showMessageBox(win, box);
    else await dialog.showMessageBox(box);
  }

  async function checkUpdateFromTray() {
    if (checkingUpdate || !tray || tray.isDestroyed()) return;
    const activeTray = tray;
    checkingUpdate = true;
    updateMenu();
    try {
      const result = await fetchLatestRelease();
      if (tray !== activeTray || activeTray.isDestroyed()) return;

      const kind = resolveUpdateKind(result);
      const releasesPage = UPDATE_REPO ? `https://github.com/${UPDATE_REPO}/releases` : '';
      let message = '사용 가능한 새 업데이트가 없습니다.';
      if (!result.ok) message = '업데이트 정보를 확인할 수 없습니다.';
      else if (kind === 'version') message = '새 버전이 있습니다.';
      else if (kind === 'build') message = '같은 버전의 새 빌드가 있습니다.';
      const lines = [`현재 버전: ${versionLabel(result.current)} (${formatAppBuildStamp(result.currentBuildStamp)})`];
      if (result.latest) lines.push(`최신 릴리스: ${versionLabel(result.latest)}`);
      if (kind && result.latestBuildStamp) lines.push(`최신 빌드: ${formatAppBuildStamp(result.latestBuildStamp)}`);
      if (!result.ok && result.error) lines.push('', result.error);
      const canOpen = Boolean(releasesPage && (kind || (result.configured && !result.ok)));
      const box = {
        type: /** @type {'info' | 'warning'} */ (result.ok ? 'info' : 'warning'),
        title: '업데이트 확인',
        message,
        detail: lines.join('\n'),
        buttons: canOpen ? ['릴리스 페이지 열기', '닫기'] : ['확인'],
        defaultId: 0,
        cancelId: canOpen ? 1 : 0,
        noLink: true,
      };
      const win = options.getMainWindow();
      // 트레이로 숨긴 창을 부모로 지정하면 결과 창이 뒤에 남을 수 있다.
      const { response } = win && !win.isDestroyed() && win.isVisible() && !win.isMinimized()
        ? await dialog.showMessageBox(win, box)
        : await dialog.showMessageBox(box);
      if (canOpen && response === 0) {
        const url = kind ? result.releaseUrl : '';
        const isReleaseUrl = url?.startsWith(`${releasesPage}/`);
        await shell.openExternal(isReleaseUrl ? url : releasesPage);
      }
    } finally {
      checkingUpdate = false;
      updateMenu();
    }
  }

  function create() {
    if (tray && !tray.isDestroyed()) return;

    tray = new Tray(resolveTrayIcon());
    tray.setToolTip(APP_NAME);
    updateMenu();

    tray.on('double-click', () => {
      options.focusMainWindow();
    });
  }

  function destroy() {
    if (tray && !tray.isDestroyed()) {
      tray.destroy();
    }
    tray = null;
  }

  function isActive() {
    return Boolean(tray && !tray.isDestroyed());
  }

  return { create, destroy, updateMenu, isActive };
}
