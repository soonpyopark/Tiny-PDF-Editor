import assert from 'node:assert/strict';
import path from 'node:path';
import test from 'node:test';
import { documentPathKey, OpenDocuments } from '../electron/openDocuments.mjs';

const file = (name) => path.resolve('test-fixtures', name);
const owner = (windowId, tabKey = '') => ({ windowId, tabKey });

test('Windows normalizes separators and case, while macOS preserves case-sensitive paths', () => {
  assert.equal(documentPathKey('C:/Reports/./Quarter.PDF', 'win32'), 'c:\\reports\\quarter.pdf');
  assert.equal(documentPathKey('\\\\NAS\\share\\Reports\\..\\sample.pdf', 'win32'), '\\\\nas\\share\\sample.pdf');
  assert.equal(documentPathKey('/Volumes/Case Sensitive/Quarter.PDF', 'darwin'), '/Volumes/Case Sensitive/Quarter.PDF');
  assert.equal(documentPathKey('Quarter.PDF', 'darwin'), '');
});

test('a PDF being opened is found across tabs and windows before the engine responds', () => {
  const docs = new OpenDocuments();
  const pdf = file('report.pdf');
  assert.equal(docs.reserve(1, 't1', pdf), null);
  docs.setPath(1, 't1', ''); // An empty renderer snapshot does not discard a pending open.
  assert.deepEqual(docs.reserve(2, '', pdf), owner(1, 't1'));
  assert.deepEqual(docs.reserve(1, 't2', pdf), owner(1, 't1'));
  assert.equal(docs.reserve(1, 't1', pdf), null);
  docs.finish(1, 't1', pdf, pdf);
  assert.deepEqual(docs.find(pdf), owner(1, 't1'));
  assert.equal(docs.find(file('other-folder/report.pdf')), null);
});

test('successful opens retain the original alias; Save As and close release old paths', () => {
  const docs = new OpenDocuments();
  const alias = file('alias.pdf');
  const original = file('original.pdf');
  const copy = file('copy.pdf');
  docs.reserve(1, '', alias);
  docs.finish(1, '', alias, original);
  docs.setPath(1, '', original);
  assert.deepEqual(docs.find(alias), owner(1));
  assert.deepEqual(docs.find(original), owner(1));
  docs.setPath(1, '', copy);
  assert.equal(docs.find(alias), null);
  assert.equal(docs.find(original), null);
  assert.deepEqual(docs.find(copy), owner(1));
  docs.setPath(1, '', '');
  assert.equal(docs.find(copy), null);
});

test('failed or cancelled opens, closed tabs and closed windows leave no pending owner', () => {
  const docs = new OpenDocuments();
  const first = file('first.pdf');
  const second = file('second.pdf');
  docs.reserve(1, '', first);
  docs.finish(1, '', first);
  assert.equal(docs.find(first), null);
  docs.reserve(1, 't1', first);
  docs.setPath(1, 't2', second);
  docs.forgetTab(1, 't1');
  docs.finish(1, 't1', first, first);
  assert.equal(docs.find(first), null);
  assert.deepEqual(docs.find(second), owner(1, 't2'));
  docs.forgetWindow(1);
  assert.equal(docs.find(second), null);
});
