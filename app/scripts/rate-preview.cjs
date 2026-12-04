'use strict';
// Render a single page without starting recognition or exposing a PDF plugin.
const fs = require('node:fs');
const path = require('node:path');
(async () => {
  const [moduleDir, input, output, pageNumber] = process.argv.slice(2);
  if (!moduleDir || !input || !output || !(pageNumber === 'count' || /^[1-9]\d{0,2}$/.test(pageNumber))) throw Error('BAD_PAGE');
  if (fs.statSync(input).size > 16 * 1024 * 1024) throw Error('SIZE_LIMIT');
  const suffix = process.platform === 'linux' ? '-gnu' : '';
  const renderer = require(path.resolve(moduleDir, '../light-ocr-' + process.platform + '-' + process.arch + suffix + '/pdfium/index.cjs'));
  const doc = await renderer.loadDocument(fs.readFileSync(input));
  try {
    if (!Number.isSafeInteger(doc.pageCount) || doc.pageCount < 1 || doc.pageCount > 200 || Number(pageNumber) > doc.pageCount)
      throw Error('BAD_PAGE');
    if (pageNumber === 'count') { process.stdout.write(String(doc.pageCount)); return; }
    const page = await doc.getPage(Number(pageNumber) - 1);
    try {
      if (![page.width, page.height].every(v => Number.isFinite(v) && v > 0)) throw Error('INVALID_GEOMETRY');
      const scale = Math.min(2.25, 1800 / Math.max(page.width, page.height));
      const bytes = await page.render({scale});
      if (!bytes.length || bytes.length > 16 * 1024 * 1024) throw Error('SIZE_LIMIT');
      fs.writeFileSync(output, bytes);
      process.stdout.write(String(doc.pageCount));
    } finally { await page.close(); }
  } finally { await doc.destroy(); }
})().catch(e => { process.stderr.write(e.message === 'BAD_PAGE' ? 'BAD_PAGE' : 'PREVIEW_FAILED'); process.exitCode = 1; });
