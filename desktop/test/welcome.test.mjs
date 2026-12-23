// 欢迎页的粒子（D78）：取样和初速度是纯函数
import assert from 'node:assert/strict';
import test from 'node:test';
import { HOLD, launch, sample } from '../renderer/js/welcome.js';

test('取样：透明的不要，颜色按 alpha 混合并收成少数几级，坐标按像素比还原', () => {
  const w = 12; const data = new Uint8ClampedArray(w * w * 4);
  for (let y = 0; y < 6; y++) for (let x = 6; x < 12; x++) data.set([72, 104, 140, 255], (y * w + x) * 4);
  const dots = sample(data, w, w, 3, 2);
  assert.equal(dots.length, 1);
  assert.deepEqual([dots[0].x, dots[0].y, dots[0].v], [4.5, 1.5, 1]);
  assert.equal(dots[0].color, 'rgb(68,102,136)');
  assert.deepEqual(sample(new Uint8ClampedArray(400), 10, 10, 3, 1), []);
});

test('散开：总体向外，而且顺着同一个方向转；外圈先走，一秒左右全部消失', () => {
  const seq = [0.1, 0.9, 0.5, 0.3, 0.7]; let i = 0;
  const dots = launch(Array.from({ length: 40 }, (_, k) => ({ x: Math.cos(k) * (20 + k), y: Math.sin(k) * (20 + k) })), 0, 0, () => seq[i++ % 5]);
  const out = dots.reduce((a, d) => a + (d.x * d.vx + d.y * d.vy) / Math.hypot(d.x, d.y), 0);
  const spin = dots.reduce((a, d) => a + (d.x * d.vy - d.y * d.vx) / Math.hypot(d.x, d.y), 0);
  assert.ok(out > 0 && spin > 0);
  assert.ok(Math.min(...dots.slice(0, 5).map((d) => d.wait)) > Math.max(...dots.slice(-3).map((d) => d.wait)) - 60);
  assert.ok(dots.every((d) => d.wait + d.life <= 1060));
  assert.equal(HOLD, 1500);
});
