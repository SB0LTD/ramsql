// Generates OG/Twitter image, icons, optimized images and manifest screenshots with Playwright.
// Usage: cd ramsql.com/tools && npm i && npx playwright install chromium && node build-assets.mjs
//   node build-assets.mjs og   only the two social cards (home + /benchmarks); run after update_benchmarks.py.
//   PW_CHANNEL=msedge uses an installed Edge instead of Playwright's Chromium.
import { chromium } from 'playwright';
import http from 'node:http';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(here, '..');
const pub = path.join(root, 'public');
const assets = path.join(root, 'assets');
const tpl = path.join(here, 'templates');
const types = { '.html': 'text/html', '.css': 'text/css', '.js': 'text/javascript', '.png': 'image/png', '.jpg': 'image/jpeg', '.ico': 'image/x-icon', '.json': 'application/json' };

const server = http.createServer((req, res) => {
  let u = decodeURIComponent(req.url.split('?')[0]);
  let base = pub;
  if (u.startsWith('/__tpl/')) { base = tpl; u = u.slice(6); }
  else if (u.startsWith('/__assets/')) { base = assets; u = u.slice(9); }
  if (u === '/') u = '/index.html';
  const f = path.join(base, u);
  if (!f.startsWith(base) || !fs.existsSync(f)) { res.writeHead(404); return res.end(); }
  res.writeHead(200, { 'content-type': types[path.extname(f)] || 'application/octet-stream' });
  fs.createReadStream(f).pipe(res);
}).listen(0);
const port = server.address().port;
const url = (p) => `http://127.0.0.1:${port}${p}`;
const out = (...p) => { const f = path.join(pub, ...p); fs.mkdirSync(path.dirname(f), { recursive: true }); return f; };

const only = process.argv[2];
const browser = await chromium.launch(process.env.PW_CHANNEL ? { channel: process.env.PW_CHANNEL } : {});

async function shot(tplName, file, { w, h, scale = 1, type = 'png', quality, transparent = false, query = '', ready = false }) {
  const ctx = await browser.newContext({ viewport: { width: w, height: h }, deviceScaleFactor: scale });
  const page = await ctx.newPage();
  await page.goto(url(`/__tpl/${tplName}${query}`));
  await page.evaluate(() => document.fonts.ready);
  if (ready) await page.waitForSelector('body[data-ready]');
  await page.waitForTimeout(400);
  const summary = await page.evaluate(() => window.ogSummary);
  await page.screenshot({ path: out(file), type, quality, omitBackground: transparent });
  await ctx.close();
  console.log('wrote', file, Math.round(fs.statSync(out(file)).size / 1024) + 'KB');
  return summary;
}

// Optimized site images (originals stay in assets/)
if (only !== 'og') {
await shot('opt-shield.html', 'img/shield.jpg', { w: 640, h: 640, type: 'jpeg', quality: 86 });
await shot('opt-chip.html', 'img/chip.png', { w: 600, h: 300, transparent: true });
}

// Social cards: 1200x630 JPEG. WhatsApp ignores images over ~300KB, so keep them small.
// The /benchmarks card is drawn from public/benchmarks/data; its file name carries the run, so chat
// apps that cache previews by image URL fetch the new one, and the page's meta tags are rewritten.
async function socialCards() {
  await shot('og.html', 'og-image.jpg', { w: 1200, h: 630, type: 'jpeg', quality: 82 });
  // GitHub social preview (repo Settings > Social preview; 1280x640, under 1 MB; uploaded by hand).
  await shot('github-social.html', 'img/github-social-preview.png', { w: 1280, h: 640 });
  // README banner (GitHub renders it at up to 1280 px wide; 2x for high-density screens).
  await shot('readme-banner.html', 'img/readme-banner.jpg', { w: 1280, h: 400, scale: 2, type: 'jpeg', quality: 84 });
  const index = JSON.parse(fs.readFileSync(path.join(pub, 'benchmarks/data/index.json'), 'utf8'));
  const run = (index.run_url || 'local').split('/').pop();
  const file = `og-benchmarks-${run}.jpg`;
  for (const old of fs.readdirSync(pub)) if (/^og-benchmarks-.*\.jpg$/.test(old) && old !== file) fs.unlinkSync(path.join(pub, old));
  const s = await shot('og-bench.html', file, { w: 1200, h: 630, type: 'jpeg', quality: 84, ready: true });
  const description = `RamSQL ${s.version} vs the fastest of PostgreSQL, IRDB, DuckDB and ClickHouse, a fresh verified answer every execution: ` +
    s.lines.map(l => `${l.label} ${l.x}×`).join(', ') + `. Public CI run ${run}.`;
  const alt = `RamSQL ${s.version} cache-proof benchmark results: ` + s.lines.map(l => `${l.label} ${l.x}x`).join(', ');
  const html = path.join(pub, 'benchmarks/index.html');
  let page = fs.readFileSync(html, 'utf8');
  const set = (attr, key, value) => {
    const re = new RegExp(`(<meta ${attr}="${key}" content=")[^"]*(")`);
    if (!re.test(page)) throw new Error(`benchmarks/index.html has no ${key} meta tag`);
    page = page.replace(re, `$1${value.replace(/"/g, '&quot;')}$2`);
  };
  const image = `https://ramsql.com/${file}`;
  set('property', 'og:image', image); set('property', 'og:image:secure_url', image); set('name', 'twitter:image', image);
  set('property', 'og:description', description); set('name', 'twitter:description', description);
  set('property', 'og:image:alt', alt); set('name', 'twitter:image:alt', alt);
  fs.writeFileSync(html, page);
  console.log('benchmarks meta ->', file, '|', description);
}
await socialCards();
if (only === 'og') { await browser.close(); server.close(); process.exit(0); }

// Icons
await shot('icon.html', 'icons/maskable-512.png', { w: 512, h: 512, query: '?pad=0.64' });
await shot('icon.html', 'icons/maskable-192.png', { w: 192, h: 192, query: '?pad=0.64' });
await shot('icon.html', 'icons/shortcut-96.png', { w: 96, h: 96, query: '?pad=0.9' });

// Manifest / store screenshots from the live page
async function page(name, w, h, scale, steps) {
  const ctx = await browser.newContext({ viewport: { width: w, height: h }, deviceScaleFactor: scale, reducedMotion: 'no-preference' });
  const p = await ctx.newPage();
  await p.goto(url('/'), { waitUntil: 'networkidle' });
  await p.evaluate(() => document.fonts.ready);
  for (const [file, sel, wait] of steps) {
    if (sel) {
      await p.evaluate((s) => { const el = document.querySelector(s); window.scrollTo(0, el.getBoundingClientRect().top + scrollY - 70); }, sel);
    } else await p.evaluate(() => scrollTo(0, 0));
    await p.waitForTimeout(wait);
    await p.screenshot({ path: out('screenshots', file), type: 'png' });
    console.log('wrote screenshots/' + file, Math.round(fs.statSync(out('screenshots', file)).size / 1024) + 'KB');
  }
  await ctx.close();
}
await page('desktop', 1280, 720, 1, [
  ['desktop-hero.png', null, 3200],
  ['desktop-benchmarks.png', '#performance', 3200],
  ['desktop-engine.png', '#license', 2400]
]);
await page('mobile', 375, 667, 2, [
  ['mobile-hero.png', null, 3200],
  ['mobile-benchmarks.png', '#chart', 3200],
  ['mobile-license.png', '#license', 2400]
]);

await browser.close();
server.close();
