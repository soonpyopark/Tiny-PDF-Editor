import assert from 'node:assert/strict';
import test from 'node:test';
import {
  buildStandaloneHtml,
  detectTextKind,
  formatJsonText,
  htmlSourceToPrintableHtml,
  isHtmlPath,
  isTextPath,
  renderMarkdown,
  textContentToHtml,
  textFileToHtml,
} from '../electron/textPdfHtml.mjs';

test('renderMarkdown strips markers and keeps structure', () => {
  const html = renderMarkdown('# 제목\n\n일반 **굵게** 와 `코드`\n\n- 첫\n- 둘\n\n> 인용\n');
  assert.match(html, /<h1>제목<\/h1>/);
  assert.match(html, /<strong>굵게<\/strong>/);
  assert.match(html, /<code>코드<\/code>/);
  assert.match(html, /<li>첫<\/li>/);
  assert.match(html, /<blockquote>/);
  assert.doesNotMatch(html, /\*\*굵게\*\*/);
  assert.doesNotMatch(html, /# 제목/);
});

test('renderMarkdown turns GFM pipe tables into HTML tables', () => {
  const html = renderMarkdown(
    '**한눈에 비교**\n| 구분 | 앞의 [백업] |\n| --- | --- |\n| **시점** | 자료 생성 직후 |\n| 성격 | **안전장치** |\n',
  );
  assert.match(html, /<table>/);
  assert.match(html, /<th>구분<\/th>/);
  assert.match(html, /<td><strong>시점<\/strong><\/td>/);
  assert.match(html, /<strong>안전장치<\/strong>/);
  assert.doesNotMatch(html, /\| --- \|/);
});

test('buildStandaloneHtml wraps body with export CSS', () => {
  const doc = buildStandaloneHtml('<p>hello</p>', 'note');
  assert.match(doc, /<!DOCTYPE html>/);
  assert.match(doc, /markdown-export/);
  assert.match(doc, /Malgun Gothic/);
  assert.match(doc, /<p>hello<\/p>/);
  assert.match(doc, /<title>note<\/title>/);
});

test('html and text path detection', () => {
  assert.equal(isHtmlPath('a.html'), true);
  assert.equal(isHtmlPath('a.HTM'), true);
  assert.equal(isTextPath('a.md'), true);
  assert.equal(isTextPath('a.json'), true);
  assert.equal(isTextPath('a.html'), true);
  assert.equal(isTextPath('a.pdf'), false);
});

test('formatJsonText pretty-prints valid JSON', () => {
  assert.equal(formatJsonText('{"a":1}'), '{\n  "a": 1\n}');
  assert.equal(formatJsonText('not-json'), 'not-json');
  const html = textFileToHtml('note.json', '{"x":true}');
  assert.match(html, /&quot;x&quot;: true/);
});

test('htmlSourceToPrintableHtml injects base and keeps body', () => {
  const out = htmlSourceToPrintableHtml(
    'D:/docs/sample.html',
    '<!DOCTYPE html><html><head><title>x</title></head><body><h1>Hi</h1></body></html>',
  );
  assert.match(out, /<base href="/);
  assert.match(out, /@page/);
  assert.match(out, /<h1>Hi<\/h1>/);
});

test('detectTextKind classifies markdown json html and plain text', () => {
  assert.equal(detectTextKind(''), null);
  assert.equal(detectTextKind('{"a":1}'), 'json');
  assert.equal(detectTextKind('# 제목\n\n- 항목\n\n**굵게**'), 'markdown');
  assert.equal(
    detectTextKind('<!DOCTYPE html><html><body><p>hi</p></body></html>'),
    'html',
  );
  assert.equal(detectTextKind('<div><p>조각</p></div>'), 'html');
  assert.equal(detectTextKind('그냥 한 줄 메모'), 'txt');
});

test('textContentToHtml renders by detected kind', () => {
  const md = textContentToHtml('markdown', '# Hello\n\nworld', 'note');
  assert.match(md, /<h1>Hello<\/h1>/);
  const json = textContentToHtml('json', '{"a":1}', 'data');
  assert.match(json, /&quot;a&quot;: 1/);
});
