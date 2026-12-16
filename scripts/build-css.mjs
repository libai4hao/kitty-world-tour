#!/usr/bin/env node
// 重新编译 Tailwind CSS 并内联进 index.html 的 <style id="tw-compiled"> 标签。
// 用法：node scripts/build-css.mjs
import { spawnSync } from 'node:child_process';
import { readFileSync, writeFileSync, rmSync, existsSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { tmpdir } from 'node:os';
import { fileURLToPath } from 'node:url';

const root = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const htmlPath = join(root, 'index.html');
const configPath = join(root, 'tailwind.config.js');
const inputPath = join(root, 'input.css');
const outPath = join(tmpdir(), `kwt-tailwind-${process.pid}.css`);

function fail(message) {
  console.error(message);
  process.exitCode = 1;
}

try {
  const res = spawnSync(
    'npx',
    ['--yes', 'tailwindcss@3.4.17', '-c', configPath, '-i', inputPath, '-o', outPath, '--minify'],
    { cwd: root, stdio: 'inherit', shell: process.platform === 'win32' },
  );
  if (res.status !== 0) {
    fail('Tailwind 编译失败，index.html 未修改。');
  } else {
    const css = existsSync(outPath) ? readFileSync(outPath, 'utf8').trim() : '';
    // 括号显式分组：产物必须非空，且包含最基本的 hidden 工具类
    const looksValid = Boolean(css) && (css.includes('.\\:hidden') || css.includes('display:none'));
    if (!looksValid) {
      fail('编译产物为空或异常，index.html 未修改。');
    } else {
      const html = readFileSync(htmlPath, 'utf8');
      const re = /<style id="tw-compiled">[\s\S]*?<\/style>/;
      if (!re.test(html)) {
        fail('index.html 中找不到 <style id="tw-compiled"> 标签。');
      } else {
        const next = html.replace(re, () => `<style id="tw-compiled">${css}</style>`);
        writeFileSync(htmlPath, next, 'utf8');
        console.log(`已内联编译样式：${(css.length / 1024).toFixed(1)} KB -> index.html`);
      }
    }
  }
} finally {
  // 无论成功失败都清掉系统临时目录里的中间产物
  if (existsSync(outPath)) rmSync(outPath, { force: true });
}