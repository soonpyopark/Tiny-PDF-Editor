/**
 * HWPX 변환 — kordoc(parse → markdown → markdownToHwpx).
 * HWP 단독 변환은 서식 보존 convertToHwpx(to-hwpx).
 * PDF로 변환하기와 같은 대화상자 UX를 위한 pick / convertOne / mergeRun API.
 */
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { app, BrowserWindow, dialog, shell } from 'electron';
import { convertToHwpx, markdownToHwpx, parse } from 'kordoc';
import { ApiError, defineApi } from '../api/registry.js';

const prefsPath = path.join(os.homedir(), '.tiny-pdf-editor-neo', 'hwpx-convert.json');
const here = path.dirname(fileURLToPath(import.meta.url));

const OCR_MODEL_FILES = ['det.onnx', 'rec_korean.onnx', 'rec_korean.yml'];

function modelsDirReady(dir) {
  return OCR_MODEL_FILES.every((name) => fs.existsSync(path.join(dir, name)));
}

/**
 * 이미지·스캔 PDF HWPX 변환은 kordoc OCR(PP-OCRv5)이 필요하다.
 * 기본은 Hugging Face → ~/.cache/kordoc 다운로드라 교육망·회사망에서 실패한다.
 *
 * 우선순위:
 *  1) 설치본 resources/kordoc-models (빌드가 직접 넣음, 사용자 폴더 쓰기/정션 불필요)
 *  2) 엔진 동결본 ocr/models
 *  3) 개발 시 저장소 ocr/models
 *
 * KORDOC_MODEL_CACHE 는 `…/ppocr/det.onnx` 형태의 부모 경로여야 한다.
 */
function ensureKordocModelCache() {
  if (String(process.env.KORDOC_MODEL_CACHE || '').trim()) {
    const existing = process.env.KORDOC_MODEL_CACHE;
    if (modelsDirReady(path.join(existing, 'ppocr'))) return existing;
  }

  /** @type {string[]} */
  const ppocrCandidates = [];
  if (app.isPackaged && process.resourcesPath) {
    ppocrCandidates.push(path.join(process.resourcesPath, 'kordoc-models', 'ppocr'));
    ppocrCandidates.push(path.join(process.resourcesPath, 'engine', '_internal', 'ocr', 'models'));
  }
  ppocrCandidates.push(
    path.resolve(here, '../../.engine-build/dist/tiny-pdf-engine/_internal/ocr/models'),
    path.resolve(here, '../../../ocr/models'),
  );

  const bundledPpocr = ppocrCandidates.find((dir) => modelsDirReady(dir));
  if (!bundledPpocr) {
    console.warn('[hwpx] bundled OCR models not found; kordoc may try network download');
    return null;
  }

  // resources/kordoc-models/ppocr 이면 그 부모를 그대로 쓴다 (정션·복사 없음).
  if (path.basename(bundledPpocr) === 'ppocr') {
    const cacheRoot = path.dirname(bundledPpocr);
    process.env.KORDOC_MODEL_CACHE = cacheRoot;
    return cacheRoot;
  }

  // 엔진 models/ 처럼 ppocr 가 아닌 폴더면 userData 아래에 ppocr 로 연결·복사한다.
  const cacheRoot = path.join(app.getPath('userData'), 'kordoc-model-cache');
  const ppocrLink = path.join(cacheRoot, 'ppocr');
  try {
    fs.mkdirSync(cacheRoot, { recursive: true });
    if (!modelsDirReady(ppocrLink)) {
      try {
        if (fs.existsSync(ppocrLink)) fs.rmSync(ppocrLink, { recursive: true, force: true });
      } catch {
        /* ignore */
      }
      try {
        fs.symlinkSync(bundledPpocr, ppocrLink, 'junction');
      } catch {
        fs.mkdirSync(ppocrLink, { recursive: true });
        for (const name of OCR_MODEL_FILES) {
          fs.copyFileSync(path.join(bundledPpocr, name), path.join(ppocrLink, name));
        }
      }
    }
    if (!modelsDirReady(ppocrLink)) {
      throw new Error(`OCR 모델 준비 실패: ${ppocrLink}`);
    }
    process.env.KORDOC_MODEL_CACHE = cacheRoot;
    return cacheRoot;
  } catch (err) {
    console.warn('[hwpx] kordoc model cache setup failed:', err);
    return null;
  }
}

function friendlyHwpxError(err) {
  const message = err instanceof Error ? err.message : String(err || '');
  if (
    /KORDOC_OFFLINE|모델 다운로드|huggingface\.co|ENOTFOUND|ECONN|ETIMEDOUT|network|네트워크|폐쇄망|OCR 모델/i.test(
      message,
    )
  ) {
    return new ApiError(
      '이미지·스캔본 HWPX 변환에 필요한 OCR 모델을 준비하지 못했습니다. 최신 설치본인지 확인해 주세요. (회사망에서는 인터넷 다운로드 없이 앱 내장 모델을 씁니다)\n\n' +
        message,
    );
  }
  if (/onnxruntime|dll|native|MODULE_NOT_FOUND|was compiled against/i.test(message)) {
    return new ApiError(
      'OCR 엔진(onnxruntime)을 불러오지 못했습니다. Visual C++ 재배포 패키지 설치 여부와 보안 프로그램의 DLL 차단을 확인해 주세요.\n\n' +
        message,
    );
  }
  return err instanceof ApiError ? err : new ApiError(message || '변환하지 못했습니다.');
}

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
 * kordoc parse() 결과의 images[] → markdownToHwpx 가 받는 { filename: bytes } 맵.
 * CLI(`kordoc 문서.pdf -o 문서.hwpx`)와 같이 그림 실데이터를 넘겨야
 * `![image](image_001.png)` 참조가 빈 placeholder 로 남지 않는다.
 * @param {import('kordoc').ExtractedImage[] | undefined} extracted
 * @returns {Record<string, Uint8Array>}
 */
function imagesFromParse(extracted) {
  /** @type {Record<string, Uint8Array>} */
  const images = {};
  for (const img of extracted || []) {
    const name = String(img?.filename || '').trim();
    if (!name || !img?.data) continue;
    images[name] = img.data instanceof Uint8Array ? img.data : new Uint8Array(img.data);
  }
  return images;
}

/**
 * 병합 시 파일마다 image_001.png 가 겹치지 않게 파일명을 바꾸고 마크다운 참조도 함께 고친다.
 * @param {string} markdown
 * @param {Record<string, Uint8Array>} images
 * @param {number} serial
 * @returns {{ markdown: string, images: Record<string, Uint8Array> }}
 */
function remapImagesForMerge(markdown, images, serial) {
  /** @type {Record<string, Uint8Array>} */
  const remapped = {};
  let text = markdown;
  for (const [filename, data] of Object.entries(images)) {
    const ext = path.extname(filename) || '.png';
    const nextName = `merge_${serial}_${filename.replace(/[^\w.-]+/g, '_') || `image${ext}`}`;
    remapped[nextName] = data;
    // ![alt](filename) 과 HTML src="filename" 둘 다 교체
    text = text.split(filename).join(nextName);
  }
  return { markdown: text, images: remapped };
}

/**
 * @param {string} source
 * @param {{ password?: string, pages?: number | number[] | string }} [opts]
 * @returns {Promise<{ markdown: string, images: Record<string, Uint8Array> }>}
 */
async function fileToMarkdown(source, opts = {}) {
  if (isMarkdownPath(source)) {
    return { markdown: fs.readFileSync(source, 'utf8'), images: {} };
  }
  // TXT/JSON/HTML 은 파일 내용을 마크다운 본문으로 (kordoc parse 대상 아님).
  const ext = extOf(source);
  if (ext === '.txt' || ext === '.json' || ext === '.html' || ext === '.htm') {
    const text = fs.readFileSync(source, 'utf8');
    const stem = path.basename(source, path.extname(source));
    return { markdown: `# ${stem}\n\n${text}`, images: {} };
  }

  const cache = ensureKordocModelCache();
  if (!cache && isRasterImageExt(ext)) {
    throw new ApiError(
      '이미지 HWPX 변환용 OCR 모델이 앱에 없습니다. 최신 설치본으로 다시 설치해 주세요.',
    );
  }
  const parseOpts = {
    // 손글씨 보조 모델 추가 다운로드를 막는다 (회사망·폐쇄망에서 실패 원인).
    ocrRec: /** @type {const} */ ('printed'),
  };
  if (opts.password) parseOpts.password = String(opts.password);
  // 「HWPX로 변환하기」와 동일하게 원본을 kordoc parse 하고, 선택 쪽만 넘긴다.
  if (opts.pages != null && opts.pages !== '') parseOpts.pages = opts.pages;
  let result;
  try {
    result = await parse(source, parseOpts);
  } catch (err) {
    throw friendlyHwpxError(err);
  }
  if (!result?.success) {
    const message = result?.error || result?.warnings?.[0]?.message || '문서를 읽지 못했습니다.';
    throw friendlyHwpxError(new Error(String(message)));
  }
  const markdown = String(result.markdown || '').trim();
  if (!markdown) throw new ApiError('문서에서 변환할 내용을 찾지 못했습니다.');
  const images = imagesFromParse(result.images);
  // 스캔 이미지(PNG 등)는 페이지 그림 + OCR 글이 같이 나온다.
  // 글이 있으면 그림 참조를 빼서 편집 가능한 한글 문서로 만들고,
  // OCR이 비면 그림만이라도 HWPX에 넣는다.
  if (isRasterImageExt(ext)) {
    return preferEditableTextFromScan(markdown, images);
  }
  return { markdown, images };
}

function isRasterImageExt(ext) {
  return ['.png', '.jpg', '.jpeg', '.bmp', '.gif', '.tif', '.tiff', '.webp'].includes(ext);
}

/**
 * 스캔본 OCR 결과가 있으면 전체 페이지 그림 참조를 제거하고 글·표만 남긴다.
 * @param {string} markdown
 * @param {Record<string, Uint8Array>} images
 */
function preferEditableTextFromScan(markdown, images) {
  const stripped = markdown
    .replace(/^!\[[^\]]*]\((image_\d+\.[a-z0-9]+)\)\s*/gim, '')
    .replace(/<img\b[^>]*\bsrc="(image_\d+\.[a-z0-9]+)"[^>]*>\s*/gi, '')
    .trim();
  if (!stripped) return { markdown, images };
  return { markdown: stripped, images: {} };
}

/**
 * OCR·PDF 파싱 결과에 섞인 탭(\\t)이 HWPX `<hp:t>` 에 들어가면
 * 한글(Hwp.exe)이 파일 오픈 시 응답 없음(UI 멈춤)에 빠진다.
 * 탭으로 칸이 나뉜 줄은 마크다운 표로 올리고, 남은 탭은 공백으로 바꾼다.
 * @param {string} markdown
 */
function sanitizeMarkdownForHwpx(markdown) {
  const lines = String(markdown || '').split(/\r?\n/);
  const out = [];
  for (let i = 0; i < lines.length; ) {
    const line = lines[i];
    if (line.includes('\t') && line.trim()) {
      /** @type {string[][]} */
      const rows = [];
      while (i < lines.length) {
        const cur = lines[i];
        if (!cur.includes('\t')) break;
        if (cur.trim()) {
          rows.push(
            cur
              .split('\t')
              .map((cell) => cell.trim())
              .filter((_, idx, arr) => !(idx === arr.length - 1 && arr[idx] === '' && arr.length > 1)),
          );
        }
        i += 1;
        // 탭 줄 사이의 빈 줄은 표 블록 안으로 흡수
        while (i < lines.length && !lines[i].trim()) i += 1;
        if (i >= lines.length || !lines[i].includes('\t')) break;
      }
      const colCount = Math.max(1, ...rows.map((row) => row.length));
      if (colCount >= 2 && rows.length >= 1) {
        const norm = rows.map((row) => {
          const next = row.slice(0, colCount);
          while (next.length < colCount) next.push('');
          return next.map((cell) => cell.replace(/\|/g, '\\|'));
        });
        out.push(`| ${norm[0].join(' | ')} |`);
        out.push(`| ${norm[0].map(() => '---').join(' | ')} |`);
        for (const row of norm.slice(1)) out.push(`| ${row.join(' | ')} |`);
        out.push('');
      } else {
        for (const row of rows) out.push(row.join(' ').replace(/\t/g, ' '));
      }
      continue;
    }
    out.push(line.replace(/\t/g, ' '));
    i += 1;
  }
  return out.join('\n');
}

/**
 * 생성 HWPX 안의 탭도 제거(방어). 마크다운 단계에서 놓친 탭이 남아도 한글이 멈추지 않게 한다.
 * @param {Buffer} hwpxBuffer
 * @returns {Promise<Buffer>}
 */
async function stripTabsFromHwpxBuffer(hwpxBuffer) {
  try {
    const JSZip = (await import('jszip')).default;
    const zip = await JSZip.loadAsync(hwpxBuffer);
    let changed = false;
    const tasks = [];
    zip.forEach((relativePath, file) => {
      if (file.dir) return;
      if (!/(^|\/)Contents\/section\d+\.xml$/i.test(relativePath) && !/header\.xml$/i.test(relativePath)) {
        return;
      }
      tasks.push(
        file.async('string').then((text) => {
          if (!text.includes('\t')) return;
          changed = true;
          zip.file(relativePath, text.replace(/\t/g, ' '));
        }),
      );
    });
    await Promise.all(tasks);
    if (!changed) return hwpxBuffer;
    return Buffer.from(await zip.generateAsync({ type: 'uint8array', compression: 'DEFLATE' }));
  } catch {
    return hwpxBuffer;
  }
}

/**
 * @param {string} markdown
 * @param {Record<string, Uint8Array>} [images]
 * @returns {Promise<Buffer>}
 */
async function markdownToHwpxBuffer(markdown, images = {}) {
  const safe = sanitizeMarkdownForHwpx(markdown);
  const opts = Object.keys(images).length ? { images } : undefined;
  const data = await markdownToHwpx(safe, opts);
  return stripTabsFromHwpxBuffer(Buffer.from(data));
}

/**
 * @param {string} source
 * @param {{ password?: string, pages?: number | number[] | string }} [opts]
 * @returns {Promise<Buffer>}
 */
async function sourceToHwpxBuffer(source, opts = {}) {
  const ext = extOf(source);
  if (ext === '.hwpx') throw new ApiError('이미 HWPX 파일입니다.');
  if (ext === '.hwp') {
    // HWP 서식 보존 변환은 쪽 단위 선택이 없다 — 전체 변환.
    const input = fs.readFileSync(source);
    const result = await convertToHwpx(input);
    const bytes = result?.data;
    if (!bytes) throw new ApiError('HWP를 HWPX로 바꾸지 못했습니다.');
    return Buffer.from(bytes instanceof ArrayBuffer ? new Uint8Array(bytes) : bytes);
  }
  if (!SUPPORTED_EXT.has(ext)) throw new ApiError('변환할 수 없는 파일 형식입니다.');
  const { markdown, images } = await fileToMarkdown(source, opts);
  return markdownToHwpxBuffer(markdown, images);
}

/**
 * 「HWPX로 변환하기」(convertOne)와 같은 kordoc 경로로 소스 → .hwpx 저장.
 * @param {string} source
 * @param {string} target
 * @param {{ password?: string, pages?: number | number[] | string }} [opts]
 */
export async function writeHwpxFromSource(source, target, opts = {}) {
  ensureKordocModelCache();
  const buffer = await sourceToHwpxBuffer(source, opts);
  fs.mkdirSync(path.dirname(target), { recursive: true });
  fs.writeFileSync(target, buffer);
  return target;
}

/**
 * 쪽 스크린샷(PNG 등)을 기능 > HWPX로 변환하기(이미지)와 동일하게 OCR → 편집 가능한 HWPX로 만든다.
 * PDF 텍스트 파싱보다 제목·표 구조가 잘 살아난다.
 * @param {string[]} imagePaths
 * @param {string} target
 */
export async function writeHwpxFromPageImages(imagePaths, target) {
  ensureKordocModelCache();
  const paths = (Array.isArray(imagePaths) ? imagePaths : []).map(String).filter((p) => p && fs.existsSync(p));
  if (!paths.length) throw new ApiError('변환할 쪽 이미지가 없습니다.');

  const parts = [];
  for (const imagePath of paths) {
    const { markdown } = await fileToMarkdown(imagePath);
    if (markdown) parts.push(markdown);
  }
  if (!parts.length) throw new ApiError('쪽 이미지에서 변환할 내용을 찾지 못했습니다.');

  const joined = parts.join('\n\n---\n\n');
  const buffer = await markdownToHwpxBuffer(joined, {});
  fs.mkdirSync(path.dirname(target), { recursive: true });
  fs.writeFileSync(target, buffer);
  return target;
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
  ensureKordocModelCache();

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

    try {
      const buffer = await sourceToHwpxBuffer(source, {
        password: body?.password ? String(body.password) : undefined,
      });
      fs.writeFileSync(target, buffer);
    } catch (err) {
      throw friendlyHwpxError(err);
    }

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

    try {
      const parts = [];
      /** @type {Record<string, Uint8Array>} */
      const mergedImages = {};
      let serial = 0;
      for (const filePath of paths) {
        if (!fs.existsSync(filePath)) throw new ApiError(`파일을 찾을 수 없습니다: ${path.basename(filePath)}`);
        const ext = extOf(filePath);
        if (!SUPPORTED_EXT.has(ext)) throw new ApiError(`변환할 수 없는 파일 형식입니다: ${path.basename(filePath)}`);
        // 병합에서는 HWPX/HWP 모두 내용 파싱
        const parsed = await fileToMarkdown(filePath, { password: passwords[filePath] });
        serial += 1;
        const remapped = remapImagesForMerge(parsed.markdown, parsed.images, serial);
        Object.assign(mergedImages, remapped.images);
        const title = path.basename(filePath);
        parts.push(`# ${title}\n\n${remapped.markdown}`);
      }

      const joined = parts.join('\n\n---\n\n');
      const buffer = await markdownToHwpxBuffer(joined, mergedImages);
      fs.writeFileSync(target, buffer);
    } catch (err) {
      throw friendlyHwpxError(err);
    }

    const prev = readPrefs();
    writePrefs({ besideSource: prev.besideSource, saveFolder: folder });
    return { path: target };
  });

  /** 변환 결과를 OS 기본 앱(한글 등)으로 연다. Tiny 에디터에서는 HWPX를 열지 않는다. */
  defineApi('hwpx.openResult', 'user', async (body) => {
    const filePath = String(body?.path || '').trim();
    if (!filePath || !fs.existsSync(filePath)) throw new ApiError('파일을 찾을 수 없습니다.');
    const err = await shell.openPath(filePath);
    if (!err) return { ok: true };

    // 확장자 연결이 깨진 PC에서는 설치된 한글(Hwp.exe)로 직접 연다.
    const hwpExe = findHwpExe();
    if (hwpExe) {
      spawn(hwpExe, [filePath], { detached: true, stdio: 'ignore' }).unref();
      return { ok: true, via: 'hwp' };
    }
    throw new ApiError(err || '변환 결과를 열 앱을 찾지 못했습니다. 한컴 한글이 설치돼 있는지 확인해 주세요.');
  });
}

function findHwpExe() {
  const pf86 = process.env['ProgramFiles(x86)'] || 'C:\\Program Files (x86)';
  const pf = process.env.ProgramFiles || 'C:\\Program Files';
  for (const root of [pf86, pf]) {
    for (const rel of [
      ['Hnc', 'Office 2024', 'HOffice130', 'Bin', 'Hwp.exe'],
      ['HNC', 'Office 2024', 'HOffice130', 'Bin', 'Hwp.exe'],
      ['Hnc', 'Office 2022', 'HOffice120', 'Bin', 'Hwp.exe'],
      ['Hnc', 'Office 2020', 'HOffice110', 'Bin', 'Hwp.exe'],
    ]) {
      const candidate = path.join(root, ...rel);
      if (fs.existsSync(candidate)) return candidate;
    }
  }
  return null;
}
