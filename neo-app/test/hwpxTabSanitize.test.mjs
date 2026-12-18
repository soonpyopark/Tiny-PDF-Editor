import assert from 'node:assert/strict';
import { markdownToHwpx } from 'kordoc';
import test from 'node:test';
import JSZip from 'jszip';

// hwpxConvert 의 sanitize 와 동일 규칙(모듈이 electron 에 묶여 있어 여기서 복제 검증).
function sanitizeMarkdownForHwpx(markdown) {
  const lines = String(markdown || '').split(/\r?\n/);
  const out = [];
  for (let i = 0; i < lines.length; ) {
    const line = lines[i];
    if (line.includes('\t') && line.trim()) {
      const rows = [];
      while (i < lines.length) {
        const cur = lines[i];
        if (!cur.includes('\t')) break;
        if (cur.trim()) rows.push(cur.split('\t').map((cell) => cell.trim()));
        i += 1;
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
        for (const row of rows) out.push(row.join(' '));
      }
      continue;
    }
    out.push(line.replace(/\t/g, ' '));
    i += 1;
  }
  return out.join('\n');
}

test('sanitizeMarkdownForHwpx turns tab columns into a markdown table', () => {
  const safe = sanitizeMarkdownForHwpx('구분\t앞의[백업]\n\n본문');
  assert.match(safe, /\| 구분 \| 앞의\[백업\] \|/);
  assert.equal(safe.includes('\t'), false);
});

test('markdownToHwpx after sanitize has no tab characters in section XML', async () => {
  const safe = sanitizeMarkdownForHwpx('구분\t앞의[백업]\n\n데이터 유지');
  const buf = Buffer.from(await markdownToHwpx(safe));
  const zip = await JSZip.loadAsync(buf);
  const sec = await zip.file('Contents/section0.xml').async('string');
  assert.equal(sec.includes('\t'), false);
});
