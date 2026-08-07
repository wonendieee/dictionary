const test = require('node:test');
const assert = require('node:assert/strict');
const progress = require('../../static/translation_progress.js');

test('formats page and block counters', () => {
  assert.equal(
    progress.format({stage: 'pdfmath', current: 1, total: 2, progress: 0.375}),
    'PDF page processing 1/2 - 38%'
  );
  assert.equal(
    progress.format({stage: 'fallback_translation', current: 18, total: 31, progress: 0.7835}),
    'Text block translation 18/31 - 78%'
  );
});

test('reconnects only for active jobs', () => {
  assert.equal(progress.shouldReconnect('translating'), true);
  assert.equal(progress.shouldReconnect('completed'), false);
  assert.equal(progress.shouldReconnect('failed'), false);
});
