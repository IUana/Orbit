// 欢迎页（D78）：每次打开都有。标志、名字、标语像写出来一样出现，停到约一秒半，再散成粒子，露出已经准备好的界面。
// 粒子的样子来自个人网站（方形小点、按亮度定大小、弹出后带阻尼）；网站上是散开再聚回来，这里只散不聚，
// 而且沿着星球的轨道方向甩出去。
// 是用户点名要的开场，所以系统关了窗口动画也照放；不想看可以在设置里改成淡出（WELCOME_KEY）。
import { $ } from './dom.js';

export const HOLD = 1500;            // 从第一帧起，欢迎页至少停这么久
const FLY = 1050;                    // 粒子从散开到消失
const GIVE_UP = 15000;               // 网关一直没有回应也要放人进去
const CELL = 3;

export const WELCOME_KEY = 'orbit.welcome';
export function welcomeMode() {        // particles（默认）/ fade
  try { return localStorage.getItem(WELCOME_KEY) === 'fade' ? 'fade' : 'particles'; } catch { return 'particles'; }
}

// ---------- 纯函数（test/welcome.test.mjs 直接测） ----------

// 像素 → 粒子：每 cell×cell 取一格，透明的不要。data 是 RGBA，w/h 是像素尺寸，ratio 是像素 / CSS 像素
export function sample(data, w, h, cell, ratio = 1) {
  const step = Math.max(1, Math.round(cell * ratio));
  const out = [];
  for (let y = 0; y + step <= h; y += step) {
    for (let x = 0; x + step <= w; x += step) {
      let r = 0; let g = 0; let b = 0; let a = 0;
      for (let j = y; j < y + step; j++) {
        for (let i = x; i < x + step; i++) {
          const k = (j * w + i) * 4;
          const al = data[k + 3];
          r += data[k] * al; g += data[k + 1] * al; b += data[k + 2] * al; a += al;
        }
      }
      const cover = a / (step * step * 255);
      if (cover < 0.14) continue;
      // 颜色收成 16 级一档：同色的一次画完，几千个点一帧只有十几次填充
      const q = (v) => Math.min(255, Math.round(v / a / 17) * 17);
      out.push({ x: (x + step / 2) / ratio, y: (y + step / 2) / ratio, v: Math.min(1, 0.35 + cover), color: `rgb(${q(r)},${q(g)},${q(b)})` });
    }
  }
  return out;
}

// 给每个粒子一个初速度：离开中心 + 沿轨道转 + 一点随机。越靠外起步越早，像一圈一圈剥开
export function launch(dots, cx, cy, rand = Math.random) {
  const far = Math.max(1, ...dots.map((d) => Math.hypot(d.x - cx, d.y - cy)));
  for (const d of dots) {
    const dx = d.x - cx; const dy = d.y - cy;
    const dist = Math.hypot(dx, dy) || 1;
    const out = 2.2 + rand() * 7;
    const spin = 2.5 + rand() * 5.5;
    d.vx = (dx / dist) * out - (dy / dist) * spin + (rand() - 0.5) * 3;
    d.vy = (dy / dist) * out + (dx / dist) * spin + (rand() - 0.5) * 3;
    d.wait = (1 - dist / far) * 190 + rand() * 60;
    d.life = 480 + rand() * 330;
  }
  return dots;
}

// ---------- 画 ----------
function capture(hello, dpr) {
  // 把页面上已经排好的标志、名字、标语照原位置画到一张离屏画布上，粒子的起点就和文字严丝合缝
  const box = hello.getBoundingClientRect();
  const c = document.createElement('canvas');
  c.width = Math.ceil(box.width * dpr);
  c.height = Math.ceil(box.height * dpr);
  const g = c.getContext('2d', { willReadFrequently: true });
  g.scale(dpr, dpr);
  const img = $('.hello-mark', hello);
  const ir = img.getBoundingClientRect();
  g.drawImage(img, ir.left - box.left, ir.top - box.top, ir.width, ir.height);
  for (const el of [$('.hello-name', hello), $('.hello-slogan', hello)]) {
    const cs = getComputedStyle(el);
    const range = document.createRange();
    range.selectNodeContents(el);
    const r = range.getBoundingClientRect();
    g.font = `${cs.fontStyle} ${cs.fontWeight} ${cs.fontSize} ${cs.fontFamily}`;
    g.letterSpacing = cs.letterSpacing === 'normal' ? '0px' : cs.letterSpacing;
    g.fillStyle = cs.color;
    const m = g.measureText('Hg');
    g.fillText(el.textContent, r.left - box.left, r.top - box.top + (r.height + m.fontBoundingBoxAscent - m.fontBoundingBoxDescent) / 2);
  }
  const dots = sample(g.getImageData(0, 0, c.width, c.height).data, c.width, c.height, CELL, dpr);
  for (const d of dots) { d.x += box.left; d.y += box.top; }
  return { dots, cx: ir.left + ir.width / 2, cy: ir.top + ir.height / 2 };
}

function scatter(el) {
  const dpr = Math.min(devicePixelRatio || 1, 2);
  const canvas = $('canvas', el);
  const hello = $('.hello', el);
  const { dots, cx, cy } = capture(hello, dpr);
  canvas.width = Math.round(innerWidth * dpr);
  canvas.height = Math.round(innerHeight * dpr);
  const g = canvas.getContext('2d');
  g.setTransform(dpr, 0, 0, dpr, 0, 0);
  launch(dots, cx, cy);
  const groups = Map.groupBy(dots, (d) => d.color);
  return new Promise((resolve) => {
    let start = 0; let last = 0;
    const tick = (now) => {
      if (!start) { start = last = now; hello.classList.add('gone'); el.classList.add('leaving'); }
      const t = now - start;
      const k = Math.min(3, (now - last) / 16.7);            // 掉帧或高刷屏都按时间走，不按帧数
      last = now;
      const drag = 0.955 ** k;
      g.clearRect(0, 0, innerWidth, innerHeight);
      for (const [color, list] of groups) {
        g.fillStyle = color;
        for (const d of list) {
          const age = t - d.wait;
          let fade = 1;
          if (age > 0) {
            d.x += d.vx * k; d.y += d.vy * k;
            d.vx *= drag; d.vy *= drag;
            fade = 1 - age / d.life;
            if (fade <= 0) continue;
          }
          const s = CELL * (0.35 + 0.65 * d.v) * (0.4 + 0.6 * fade);
          g.globalAlpha = Math.min(1, fade * 1.5);
          g.fillRect(d.x - s / 2, d.y - s / 2, s, s);
        }
      }
      if (t < FLY) requestAnimationFrame(tick); else resolve();
    };
    requestAnimationFrame(tick);
  });
}

// ---------- 流程 ----------
let ready;
const whenReady = new Promise((r) => { ready = r; });
export const welcomeReady = () => ready();            // 界面准备好了（历史已经画上，或者连不上、要露出错误提示）

export function welcomeStatus(text) {                 // 网关要现启动时会慢几秒：说清楚在等什么
  const w = $('#splash .hello-wait');
  if (w) w.textContent = text || '';
}

const sleep = (ms) => new Promise((r) => { setTimeout(r, ms); });

export async function playWelcome() {
  const el = $('#splash');
  const calm = welcomeMode() === 'fade';
  el.classList.toggle('calm', calm);
  const img = $('.hello-mark', el);
  img.src = matchMedia('(prefers-color-scheme: dark)').matches ? 'assets/orbit-mark-dark.png' : 'assets/orbit-mark.png';
  await Promise.race([sleep(400), Promise.all([img.decode().catch(() => {}),
    document.fonts.load('300 92px Newsreader', 'Orbit'), document.fonts.load('italic 400 21px Newsreader', 'Keep')])]);
  el.classList.add('in');
  const slow = setTimeout(() => $('.hello-wait', el)?.classList.add('on'), HOLD + 500);
  await Promise.all([sleep(HOLD), Promise.race([whenReady, sleep(GIVE_UP)])]);
  clearTimeout(slow);
  $('.hello-wait', el).classList.remove('on');
  try {
    if (calm || document.hidden) {                 // 窗口在后台时没有动画帧，直接收起
      el.classList.add('leaving');
      $('.hello', el).classList.add('gone');
      await sleep(calm ? 650 : 0);
    } else {
      await Promise.race([scatter(el), sleep(FLY + 1500)]);
    }
  } catch (e) { console.error(e); }
  el.remove();
}
