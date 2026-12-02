/**
 * HWPX 변환 — kordoc(parse → markdown → markdownToHwpx).
 * HWP 단독 변환은 서식 보존 convertToHwpx(to-hwpx).
 * PDF로 변환하기와 같은 대화상자 UX를 위한 pick / convertOne / mergeRun API.
 */
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { BrowserWindow, dialog, shell } from 'electron';
import { convertToHwpx, markdownToHwpx, parse } from 'kordoc';
import { ApiError, defineApi } from '../api/registry.js';

const prefsPath = path.join(os.homedir(), '.tiny-pdf-editor-neo', 'hwpx-convert.json');

const OPEN_FILTERS = [
  { name: 'PDF', extensions: ['pdf'] },
  { name: '이미지', extensions: ['png', 'jpg', 'jpeg', 'bmp', 'gif', 'tif', 'tiff', 'webp'] },
  { name: '한글', extensions: ['hwp', 'hwpx'] },
  { name: 'Word·PowerPoint·Excel', extensions: ['docx', 'pptx', 'xlsx', 'xls'] },
  { name: '텍스트·HTML', extensions: ['txt', 'md', 'markdown', 'json', 'html', 'htm'] },
];

const SUPPORTED_EXT = new Set([
  '.pdf',
  '.png',
  '.jpg',
  '.jpeg',
  '.bmp',
  '.gif',
  '.tif',
  '.tiff',
  '.webp',
  '.hwp',
  '.hwpx',
  '.docx',
  '.pptx',
  '.xlsx',
  '.xls',
  '.txt',
  '.md',
  '.markdown',
  '.json',
  '.html',
  '.htm',
]);

function ownerWindow() {
  return BrowserWindow.getFocusedWindow() ?? BrowserWindow.getAllWindows()[0];
}

function isDirectory(target) {
  try {
    return fs.statSync(target).isDirectory();
  } catch {
    return false;
  }
}

function defaultSaveFolder() {
  const downloads = path.join(os.homedir(), 'Downloads');
  return isDirectory(downloads) ? downloads : os.homedir();
}

function readPrefs() {
  const fallback = { besideSource: true, saveFolder: defaultSaveFolder() };
  try {
    const raw = JSON.parse(fs.readFileSync(prefsPath, 'utf8'));
    const folder = String(raw?.saveFolder || '');
    return {
      besideSource: typeof raw?.besideSource === 'boolean' ? raw.besideSource : fallback.besideSource,
      saveFolder: folder && isDirectory(folder) ? folder : fallback.saveFolder,
    };
  } catch {
    return fallback;
  }
}

function writePrefs(prefs) {
  fs.mkdirSync(path.dirname(prefsPath), { recursive: true });
  fs.writeFileSync(prefsPath, JSON.stringify(prefs, null, 2), 'utf8');
}

function sanitizeName(name) {
  const cleaned = String(name || '')
    .trim()
    .replace(/[<>:"/\\|?*\u0000-\u001f]/g, '_')
    .replace(/[. ]+$/g, '');
  return cleaned || '병합';
}

/** 같은 이름이 있으면 "이름 (2).hwpx" … */
function uniqueHwpxPath(folder, stemName) {
  let candidate = path.join(folder, `${stemName}.hwpx`);
  if (!fs.existsSync(candidate)) return candidate;
  for (let index = 2; ; index += 1) {
    candidate = path.join(folder, `${stemName} (${index}).hwpx`);
    if (!fs.existsSync(candidate)) return candidate;
  }
}

function extOf(filePath) {
  return path.extname(String(filePath || '')).toLowerCase();
}

function isMarkdownPath(filePath) {
  const ext = extOf(filePath);
  return ext === '.md' || ext === '.markdown';
}

/**
 * @param {string} source
 * @param {{ password?: string }} [opts]
 * @returns {Promise<string>}
 */
async function fileToMarkdown(source, opts = {}) {
  if (isMarkdownPath(source)) {
    return fs.readFileSync(source, 'utf8');
  }
  // TXT/JSON/HTML 은 파일 내용을 마크다운 본문으로 (kordoc parse 대상 아님).
  const ext = extOf(source);
  if (ext === '.txt' || ext === '.json' || ext === '.html' || ext === '.htm') {
    const text = fs.readFileSync(source, 'utf8');
    const stem = path.basename(source, path.extname(source));
    return `# ${stem}\n\n${text}`;
  }

  const parseOpts = {};
  if (opts.password) parseOpts.password = String(opts.password);
  const result = await parse(source, parseOpts);
  if (!result?.success) {
    const message = result?.error || result?.warnings?.[0]?.message || '문서를 읽지 못했습니다.';
    throw new ApiError(String(message));
  }
  const markdown = String(result.markdown || '').trim();
  if (!markdown) throw new ApiError('문서에서 변환할 내용을 찾지 못했습니다.');
  return markdown;
}

/**
 * @param {string} markdown
 * @returns {Promise<Buffer>}
 */
async function markdownToHwpxBuffer(markdown) {
  const data = await markdownToHwpx(markdown);
  return Buffer.from(data);
}

/**
 * @param {string} source
 * @param {{ password?: string }} [opts]
 * @returns {Promise<Buffer>}
 */
async function sourceToHwpxBuffer(source, opts = {}) {
  const ext = extOf(source);
  if (ext === '.hwpx') throw new ApiError('이미 HWPX 파일입니다.');
  if (ext === '.hwp') {
    const input = fs.readFileSync(source);
    const result = await convertToHwpx(input);
    const bytes = result?.data;
    if (!bytes) throw new ApiError('HWP를 HWPX로 바꾸지 못했습니다.');
    return Buffer.from(bytes instanceof ArrayBuffer ? new Uint8Array(bytes) : bytes);
  }
  if (!SUPPORTED_EXT.has(ext)) throw new ApiError('변환할 수 없는 파일 형식입니다.');
  const markdown = await fileToMarkdown(source, opts);
  return markdownToHwpxBuffer(markdown);
}

function resolveTarget(source, { besideSource, folder, overwrite }) {
  const saveFolder = besideSource ? path.dirname(source) : String(folder || '').trim();
  if (!saveFolder || !isDirectory(saveFolder)) throw new ApiError('유효한 저장 폴더를 지정해 주세요.');
  const stemName = path.basename(source, path.extname(source));
  const target = overwrite
    ? path.join(saveFolder, `${stemName}.hwpx`)
    : uniqueHwpxPath(saveFolder, stemName);
  return { saveFolder, target };
}

export function register() {
  defineApi('hwpx.convertState', 'user', async () => {
    const prefs = readPrefs();
    return {
      besideSource: prefs.besideSource,
      saveFolder: prefs.saveFolder,
    };
  });

  defineApi('hwpx.pickFiles', 'user', async () => {
    const win = ownerWindow();
    const options = {
      title: 'HWPX 변환 - 파일 추가',
      filters: OPEN_FILTERS,
      properties: ['openFile', 'multiSelections'],
    };
    const picked = win ? await dialog.showOpenDialog(win, options) : await dialog.showOpenDialog(options);
    if (picked.canceled || !picked.filePaths.length) return { canceled: true, paths: [] };
    return { canceled: false, paths: picked.filePaths };
  });

  defineApi('hwpx.pickFolder', 'user', async () => {
    const win = ownerWindow();
    const options = { title: '파일이 있는 폴더 선택', properties: ['openDirectory'] };
    const picked = win ? await dialog.showOpenDialog(win, options) : await dialog.showOpenDialog(options);
    if (picked.canceled || !picked.filePaths[0]) return { canceled: true, paths: [] };
    const folder = picked.filePaths[0];
    const paths = fs
      .readdirSync(folder, { withFileTypes: true })
      .filter((entry) => entry.isFile() && SUPPORTED_EXT.has(path.extname(entry.name).toLowerCase()))
      .map((entry) => path.join(folder, entry.name))
      .sort();
    return { canceled: false, paths };
  });

  defineApi('hwpx.pickSaveFolder', 'user', async () => {
    const win = ownerWindow();
    const options = { title: '저장 폴더 선택', properties: ['openDirectory', 'createDirectory'] };
    const picked = win ? await dialog.showOpenDialog(win, options) : await dialog.showOpenDialog(options);
    if (picked.canceled || !picked.filePaths[0]) return { canceled: true };
    const prev = readPrefs();
    writePrefs({ besideSource: false, saveFolder: picked.filePaths[0] });
    // besideSource 는 대화상자에서 따로 바꾸므로 폴더만 갱신해도 됨 — 여기서는 지정 폴더 선택 의도에 맞춤
    void prev;
    return { canceled: false, folder: picked.filePaths[0] };
  });

  /**
   * 개별 변환: 파일 하나 → .hwpx
   *   - .hwp → convertToHwpx (서식 보존)
   *   - 그 외 → parse → markdown → markdownToHwpx
   *   - .hwpx → 거부
   */
  defineApi('hwpx.convertOne', 'user', async (body) => {
    const source = String(body?.source || '').trim();
    if (!source || !fs.existsSync(source)) throw new ApiError('파일을 찾을 수 없습니다.');

    const besideSource = Boolean(body?.besideSource);
    const { saveFolder, target } = resolveTarget(source, {
      besideSource,
      folder: body?.folder,
      overwrite: Boolean(body?.overwrite),
    });

    const buffer = await sourceToHwpxBuffer(source, {
      password: body?.password ? String(body.password) : undefined,
    });
    fs.writeFileSync(target, buffer);

    const prev = readPrefs();
    writePrefs({
      besideSource,
      saveFolder: besideSource ? prev.saveFolder : saveFolder,
    });
    return { path: target };
  });

  /**
   * 병합: 목록 순서대로 마크다운으로 읽은 뒤 이어 붙여 하나의 HWPX.
   * HWP 도 병합 시에는 내용 파싱 경로(서식 보존 to-hwpx 가 아님).
   */
  defineApi('hwpx.mergeRun', 'user', async (body) => {
    const paths = Array.isArray(body?.paths) ? body.paths.map(String).filter(Boolean) : [];
    if (!paths.length) throw new ApiError('병합할 파일이 없습니다.');
    const folder = String(body?.folder || '').trim();
    if (!folder || !isDirectory(folder)) throw new ApiError('유효한 저장 폴더를 지정해 주세요.');
    const target = path.join(folder, `${sanitizeName(body?.name)}.hwpx`);
    if (fs.existsSync(target) && !body?.overwrite) return { exists: true, target };

    const passwords =
      body?.passwords && typeof body.passwords === 'object' && !Array.isArray(body.passwords)
        ? /** @type {Record<string, string>} */ (body.passwords)
        : {};

    const parts = [];
    for (const filePath of paths) {
      if (!fs.existsSync(filePath)) throw new ApiError(`파일을 찾을 수 없습니다: ${path.basename(filePath)}`);
      const ext = extOf(filePath);
      if (!SUPPORTED_EXT.has(ext)) throw new ApiError(`변환할 수 없는 파일 형식입니다: ${path.basename(filePath)}`);
      // 병합에서는 HWPX/HWP 모두 내용 파싱
      const markdown = await fileToMarkdown(filePath, { password: passwords[filePath] });
      const title = path.basename(filePath);
      parts.push(`# ${title}\n\n${markdown}`);
    }

    const joined = parts.join('\n\n---\n\n');
    const buffer = await markdownToHwpxBuffer(joined);
    fs.writeFileSync(target, buffer);

    const prev = readPrefs();
    writePrefs({ besideSource: prev.besideSource, saveFolder: folder });
    return { path: target };
  });

  /** 변환 결과를 OS 기본 앱(한글 등)으로 연다. Tiny 에디터에서는 HWPX를 열지 않는다. */
  defineApi('hwpx.openResult', 'user', async (body) => {
    const filePath = String(body?.path || '').trim();
    if (!filePath || !fs.existsSync(filePath)) throw new ApiError('파일을 찾을 수 없습니다.');
    const err = await shell.openPath(filePath);
    if (err) throw new ApiError(err);
    return { ok: true };
  });
}
