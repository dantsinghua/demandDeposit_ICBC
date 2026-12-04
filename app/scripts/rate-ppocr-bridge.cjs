'use strict';
// Same bundled PP-OCR engine; local PDFium rasterization, no network or new model.
const fs = require('node:fs');
const path = require('node:path');
(async () => {
  const [moduleArgument, fileArgument, directoryArgument] = process.argv.slice(2);
  if (!moduleArgument || !fileArgument || !directoryArgument) throw new Error('ARGUMENTS_REQUIRED');
  const file = path.resolve(fileArgument), output = path.resolve(directoryArgument);
  const size = fs.statSync(file).size;
  if (!size || size > 16 * 1024 * 1024) throw new Error('FILE_SIZE_LIMIT');
  const bytes = fs.readFileSync(file), modulePath = path.resolve(moduleArgument);
  const { createEngine } = require(modulePath);
  const engine = await createEngine({ execution: { provider: 'cpu' } });
  const timer = setTimeout(() => process.exit(3), 175000);
  const pages = [];
  let pixels = 0;
  async function readPage(bytes, index) {
    const result = await engine.recognizeEncoded(bytes);
    pixels += result.imageWidth * result.imageHeight;
    if (pixels > 80 * 1024 * 1024) throw new Error('PIXEL_LIMIT');
    const preview = path.join(output, `page-${index}.png`);
    fs.writeFileSync(preview, bytes);
    pages.push({ index, width: result.imageWidth, height: result.imageHeight,
      model_bundle_id: result.modelBundleId, preview,
      lines: (result.lines || []).map(line => ({ text: String(line.text || ''), confidence: Number(line.confidence || 0),
        box: (line.box || []).map(p => ({ x: p.x, y: p.y })) })) });
  }
  try {
    if (bytes.subarray(0, 5).toString('ascii') === '%PDF-') {
      const suffix = process.platform === 'linux' ? '-gnu' : '';
      const renderer = require(path.resolve(modulePath, `../light-ocr-${process.platform}-${process.arch}${suffix}/pdfium/index.cjs`));
      const doc = await renderer.loadDocument(bytes);
      try {
        if (!doc.pageCount || doc.pageCount > 20) throw new Error('PAGE_LIMIT');
        for (let index = 0; index < doc.pageCount; index++) {
          const page = await doc.getPage(index);
          try {
            const scale = 150 / 72;
            const count = Math.ceil(page.width * scale) * Math.ceil(page.height * scale);
            if (!Number.isSafeInteger(count) || count > 16 * 1024 * 1024 || pixels + count > 80 * 1024 * 1024) throw new Error('PIXEL_LIMIT');
            await readPage(await page.render({ scale }), index);
          } finally { await page.close(); }
        }
      } finally { await doc.destroy(); }
    } else { await readPage(bytes, 0); }
    process.stdout.write(JSON.stringify({ backend: 'ppocr', model: 'ppocrv6-small', pages }));
  } finally { clearTimeout(timer); await engine.close(); }
})().catch(() => { process.stderr.write('RATE_OCR_FAILED\n'); process.exitCode = 1; });
