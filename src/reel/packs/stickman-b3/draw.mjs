// Original action study: press the switch, light the lamp, release the hand.
import {createRequire} from 'node:module';
import {readFileSync, writeFileSync} from 'node:fs';
import {join} from 'node:path';
import {drawB3Shape, keyState, validateB3} from './b3-graphics.mjs';

const require = createRequire(import.meta.url);
const node = process.versions.node;
if (Number(node.split('.')[0]) < 20) {
  throw new Error('Use Node >=20. See the pack README.');
}
const [, , , directory, count, cue, canvasPath] = process.argv;
const {createCanvas, GlobalFonts} = require(canvasPath);
const press = Number(cue);
const canvas = createCanvas(540, 960);
const ctx = canvas.getContext('2d');
const ink = '#10253a', mint = '#6cf2c0', gold = '#ffcc52', paper = '#fff6dc';
const hand = {keys: [
  {t: press - 14, x: 209, y: 518}, {t: press, x: 336, y: 445},
  {t: press + 4, x: 336, y: 445}, {t: press + 14, x: 209, y: 518},
]};
function shape(x, y, layer) {
  validateB3([layer]);
  ctx.save();
  ctx.translate(x, y);
  drawB3Shape(ctx, layer);
  ctx.restore();
}
function circle(x, y, r, fill) {
  shape(x-r, y-r, {type: 'ellipse', w: 2*r, h: 2*r, fill});
}
function line(stroke, lineWidth, ...points) {
  const commands = points.map(([x,y], i) => [i ? 'L' : 'M', x, y]);
  shape(0, 0, {type: 'path', commands, fill: 'none', stroke, lineWidth});
}
const cues = JSON.parse(readFileSync(join(directory, 'caption-cues.json'), 'utf8'));
const captionFont = cues.length
  ? ['Arial', 'DejaVu Sans', 'Noto Sans'].find(family => GlobalFonts.has(family))
  : undefined;
if (cues.length && !captionFont) {
  throw new Error('Vietnamese captions need Arial, DejaVu Sans or Noto Sans available to Canvas.');
}
const captions = cues.map(({text, on, off}, index) => {
  const lines = text.split('\n');
  for (let size = 36; size >= 26; --size) {
    const font = `bold ${size}px "${captionFont}"`;
    ctx.font = font;
    if (lines.every(line => ctx.measureText(line).width <= 436)) {
      return {lines, on, off, font};
    }
  }
  throw new Error(`caption_cues[${index}]: shorten the caption or add a line break.`);
});
function drawCaption({lines, font}) {
  ctx.font = font;
  ctx.fillStyle = paper;
  ctx.textAlign = 'center';
  ctx.textBaseline = 'alphabetic';
  let y = 816 - 45 * (lines.length - 1);
  for (const line of lines) {
    ctx.fillText(line, 270, y);
    y += 45;
  }
}
let captionIndex = 0;
for (let t = 0; t < Number(count); ++t) {
  const lit = t >= press;
  const {x, y} = keyState(hand, t);
  const reach = (x - 209) / 127;
  ctx.fillStyle = ink;
  ctx.fillRect(0, 0, 540, 960);
  line('#49647a', 4, [48,664], [492,664]);
  line(lit ? mint : '#49647a', 7, [389,445], [389,308]);
  if (lit) {
    const glow = ctx.createRadialGradient(389,239,30,389,239,136);
    glow.addColorStop(0, '#ffc93f88'); glow.addColorStop(1, '#ffc93f00');
    ctx.fillStyle = glow; ctx.fillRect(249,99,280,280);
    for (let i = 0; i < 7; i++) {
      const a = Math.PI * (0.8 + i * 1.4 / 6);
      const ray = r => [389 + Math.cos(a)*r, 239 + Math.sin(a)*r];
      line(gold, 6, ray(70), ray(88 + 14*Math.exp(-(t-press)/5)));
    }
  }
  circle(389,239,51,lit ? gold : '#49647a');
  line(paper, 14, [370,297], [408,297]);
  shape(349,390,{type:'rect', w:80, h:110, radius:18, fill:'#49647a'});
  shape(346,422,{type:'rect', w:41, h:46, radius:9, fill:lit ? mint : gold});
  line(paper, 18, [91,653], [151,536], [201,653]);
  line(mint, 25, [151,536], [151+37*reach,420]);
  circle(151+37*reach,353,47,paper);
  circle(172+37*reach,347,6,ink);
  line(paper, 15, [151+37*reach,420], [173+82*reach,498-38*reach], [x,y]);
  circle(x,y,11,paper);
  if (captions[captionIndex]?.off === t) captionIndex++;
  const caption = captions[captionIndex];
  if (caption && caption.on <= t) drawCaption(caption);
  writeFileSync(join(directory, String(t).padStart(3,'0')+'.png'), canvas.toBuffer('image/png'));
}
console.log(JSON.stringify({node, platform: process.platform, arch: process.arch, caption_font: captionFont}));
