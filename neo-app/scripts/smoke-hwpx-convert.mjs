/**
 * kordoc PDF/MD → HWPX (+ optional HWP) smoke under Electron.
 * run: node node_modules/electron/cli.js scripts/smoke-hwpx-convert.mjs
 */
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { app } from 'electron';
import { convertToHwpx, markdownToHwpx, parse } from 'kordoc';

const here = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(here, '..');
const keepDir = path.join(root, '.cache', 'smoke-hwpx-convert');
fs.mkdirSync(keepDir, { recursive: true });

app.on('window-all-closed', (event) => {
  event.preventDefault?.();
});

async function fileToMarkdown(source) {
  const ext = path.extname(source).toLowerCase();
  if (ext === '.md' || ext === '.markdown') return fs.readFileSync(source, 'utf8');
  if (ext === '.txt' || ext === '.json' || ext === '.html' || ext === '.htm') {
    return `# ${path.basename(source, ext)}\n\n${fs.readFileSync(source, 'utf8')}`;
  }
  const result = await parse(source);
  if (!result?.success) throw new Error(result?.error || 'parse failed');
  return String(result.markdown || '');
}

async function main() {
  app.setPath('userData', path.join(os.tmpdir(), 'tiny-neo-smoke-hwpx-userdata'));
  await app.whenReady();

  const pdf = path.resolve(root, '..', 'test_gray.pdf');
  if (!fs.existsSync(pdf)) throw new Error(`missing ${pdf}`);

  const mdFromPdf = await fileToMarkdown(pdf);
  const fromPdf = Buffer.from(await markdownToHwpx(mdFromPdf));
  const outPdf = path.join(keepDir, 'from-pdf.hwpx');
  fs.writeFileSync(outPdf, fromPdf);

  const mdPath = path.join(keepDir, 'sample.md');
  fs.writeFileSync(mdPath, '# 스모크\n\n- 하나\n- 둘\n', 'utf8');
  const fromMd = Buffer.from(await markdownToHwpx(await fileToMarkdown(mdPath)));
  const outMd = path.join(keepDir, 'from-md.hwpx');
  fs.writeFileSync(outMd, fromMd);

  const merged = Buffer.from(
    await markdownToHwpx(`# a\n\n${mdFromPdf}\n\n---\n\n# b\n\n${await fileToMarkdown(mdPath)}`),
  );
  const outMerge = path.join(keepDir, 'merged.hwpx');
  fs.writeFileSync(outMerge, merged);

  let hwpNote = 'skipped (no .hwp sample)';
  const hwpCandidate = path.resolve(root, '..', 'sample.hwp');
  if (fs.existsSync(hwpCandidate)) {
    const converted = await convertToHwpx(fs.readFileSync(hwpCandidate));
    const outHwp = path.join(keepDir, 'from-hwp.hwpx');
    fs.writeFileSync(outHwp, Buffer.from(converted.data instanceof ArrayBuffer ? new Uint8Array(converted.data) : converted.data));
    hwpNote = `from-hwp.hwpx ${fs.statSync(outHwp).size}`;
  }

  if (fromPdf.length < 1000 || fromMd.length < 1000 || merged.length < 1000) {
    throw new Error(`HWPX too small pdf=${fromPdf.length} md=${fromMd.length} merge=${merged.length}`);
  }

  const report = `OK pdf=${fromPdf.length} md=${fromMd.length} merge=${merged.length} hwp=${hwpNote}\n`;
  fs.writeFileSync(path.join(keepDir, 'ok.txt'), report, 'utf8');
  process.stdout.write(report);
  app.exit(0);
}

main().catch((err) => {
  const message = err instanceof Error ? err.stack || err.message : String(err);
  fs.writeFileSync(path.join(keepDir, 'error.txt'), message, 'utf8');
  process.stderr.write(`${message}\n`);
  app.exit(1);
});
