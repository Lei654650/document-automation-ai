import assert from 'node:assert/strict';
import { test } from 'node:test';
import { isArchiveUpload, UPLOAD_ACCEPT, validateUploadSelection } from '../src/utils/upload-selection.js';

const file = (name, size = 12, lastModified = 1700000000000) => ({ name, size, lastModified });

test('mixed upload accepts correct files without accepting empty or unknown formats', () => {
  const good = file('table.XLSX');
  const result = validateUploadSelection([good, file('empty.pdf', 0), file('drawing.dwg'), file('file')]);
  assert.deepEqual(result.accepted, [good]);
  assert.deepEqual(result.issues, [
    { name: 'empty.pdf', reason: 'empty' },
    { name: 'drawing.dwg', reason: 'unsupported' },
    { name: 'file', reason: 'unsupported' },
  ]);
});

test('a duplicate in the same selection or in the current queue is not added twice', () => {
  const existing = file('existing.docx');
  const newFile = file('slides.PPTX');
  const updated = file('existing.docx', 12, 1700000000001);
  assert.deepEqual(validateUploadSelection([existing, newFile, newFile, updated], [existing]), {
    accepted: [newFile, updated],
    issues: [
      { name: 'existing.docx', reason: 'duplicate' },
      { name: 'slides.PPTX', reason: 'duplicate' },
    ],
  });
});

test('supported text and image capabilities remain available; archive suffixes are case independent', () => {
  const selected = [file('notes.TXT'), file('data.json'), file('photo.webp'), file('fixtures.TAR.GZ')];
  assert.deepEqual(validateUploadSelection(selected).accepted, selected);
  assert.doesNotMatch(UPLOAD_ACCEPT, /\.dwg|\.exe/);
  assert.equal(isArchiveUpload(selected[3]), true);
  assert.equal(isArchiveUpload(selected[2]), false);
});

test('canceled file picker returns an empty result', () => {
  assert.deepEqual(validateUploadSelection(null), { accepted: [], issues: [] });
});
