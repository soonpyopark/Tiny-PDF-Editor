/**
 * Copy repo OCR models into neo-app/build/kordoc-models/ppocr for electron-builder extraResources.
 * @param {string} projectRoot neo-app/
 * @returns {string} destination ppocr directory
 */
import fs from 'node:fs';
import path from 'node:path';

const REQUIRED = ['det.onnx', 'rec_korean.onnx', 'rec_korean.yml'];

export function stageKordocModels(projectRoot) {
  const repoModels = path.resolve(projectRoot, '..', 'ocr', 'models');
  const dest = path.join(projectRoot, 'build', 'kordoc-models', 'ppocr');
  if (!REQUIRED.every((name) => fs.existsSync(path.join(repoModels, name)))) {
    throw new Error(
      `OCR 모델이 없습니다: ${repoModels} (${REQUIRED.join(', ')}). 저장소 루트에서 scripts/ensure-ocr-models.mjs 를 실행하세요.`,
    );
  }
  fs.mkdirSync(dest, { recursive: true });
  for (const name of REQUIRED) {
    fs.copyFileSync(path.join(repoModels, name), path.join(dest, name));
  }
  return dest;
}
