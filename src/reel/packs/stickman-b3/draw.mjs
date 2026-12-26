// Original action study: press the switch, toggle the lamp, release the hand.
import {createRequire} from 'node:module';
import {readFileSync, writeFileSync} from 'node:fs';
import {join} from 'node:path';
import {drawB3Shape, keyState, validateB3} from './b3-graphics.mjs';

const require = createRequire(import.meta.url);
const node = process.versions.node;
if (Number(node.split('.')[0]) < 20) {
  throw new Error('Use Node >=20. See the pack README.');
}
const [, , , directory, count, cue, canvasPath, sceneId, fontPath, captionFont, action = 'on'] = process.argv;
// The pilot omits the action; Short scenes name the lamp state after contact.
if (action !== 'on' && action !== 'off') throw new Error('Expected action on or off.');
if (fontPath) process.env.DISABLE_SYSTEM_FONTS_LOAD = '1';
const {createCanvas, GlobalFonts} = require(canvasPath);
const press = Number(cue);
const canvas = createCanvas(540, 960);
const ctx = canvas.getContext('2d');
const ink = '#10253a', mint = '#6cf2c0', gold = '#ffcc52', paper = '#fff6dc', unlit = '#49647a';
const approach = press - 14, release = press + 14;
const lamp = {x: 389, y: 239, r: 51};
const button = {x: 346, y: 422, w: 41, h: 46};
const ground = {left: 48, right: 492, y: 664};
const handRadius = 11;
const hand = {keys: [
  {t: approach, x: 209, y: 518}, {t: press, x: 336, y: 445},
  {t: press + 4, x: 336, y: 445}, {t: release, x: 209, y: 518},
]};
const lampIsLit = frame => action === 'off' ? frame < press : frame >= press;
const lampColor = lit => lit ? gold : unlit;
const buttonColor = lit => lit ? mint : gold;
const rgb = fill => [1, 3, 5].map(start => Number.parseInt(fill.slice(start, start + 2), 16));
function probe(bounds, fill) {
  const [x, y, w, h] = bounds;
  return {
    bounds,
    box: [Math.floor(x + w / 2) - 4, Math.floor(y + h / 2) - 4, 8, 8],
    rgb: rgb(fill),
  };
}
function circleBounds(x, y, r) {
  const left = Math.floor(x - r), top = Math.floor(y - r);
  return [left, top, Math.ceil(x + r) - left, Math.ceil(y + r) - top];
}
const poses = Array.from({length: release - approach + 1}, (_, i) => {
  const {x, y} = keyState(hand, approach + i);
  // Round the actual center, not the midpoint of outward-rounded bounds.
  return {
    bounds: circleBounds(x, y, handRadius),
    box: [Math.round(x) - 4, Math.round(y) - 4, 8, 8],
    rgb: rgb(paper),
  };
});
const checkpoints = [['start', approach], ['contact', press], ['end', release]].map(([phase, frame]) => {
  const lit = lampIsLit(frame);
  return {
    phase, frame,
    subjects: {
      hand: poses[frame - approach],
      switch: probe([button.x, button.y, button.w, button.h], buttonColor(lit)),
      lamp: probe(circleBounds(lamp.x, lamp.y, lamp.r), lampColor(lit)),
    },
  };
});
writeFileSync(join(directory, 'action-plan.json'), JSON.stringify({
  scene_id: sceneId, ground: {line: [ground.left, ground.right, ground.y], rgb: rgb(unlit)}, checkpoints,
  hold_end: hand.keys[2].t, poses,
}));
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
if (fontPath && !GlobalFonts.registerFromPath(fontPath, captionFont)) {
  throw new Error('Canvas could not load the selected caption font.');
}
const captions = cues.map(({text, on, off}, index) => {
  const lines = text.split('\n');
  for (let size = 36; size >= 26; --size) {
    const font = `${size}px "${captionFont}"`;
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
  const lit = lampIsLit(t);
  const {x, y} = keyState(hand, t);
  const reach = (x - 209) / 127;
  ctx.fillStyle = ink;
  ctx.fillRect(0, 0, 540, 960);
  line(unlit, 4, [ground.left,ground.y], [ground.right,ground.y]);
  line(lit ? mint : '#49647a', 7, [389,445], [389,308]);
  if (lit) {
    const glow = ctx.createRadialGradient(389,239,30,389,239,136);
    glow.addColorStop(0, '#ffc93f88'); glow.addColorStop(1, '#ffc93f00');
    ctx.fillStyle = glow; ctx.fillRect(249,99,280,280);
    const rayEnd = action === 'off' ? 88 : 88 + 14*Math.exp(-(t-press)/5);
    for (let i = 0; i < 7; i++) {
      const a = Math.PI * (0.8 + i * 1.4 / 6);
      const ray = r => [389 + Math.cos(a)*r, 239 + Math.sin(a)*r];
      line(gold, 6, ray(70), ray(rayEnd));
    }
  }
  circle(lamp.x,lamp.y,lamp.r,lampColor(lit));
  line(paper, 14, [370,297], [408,297]);
  shape(349,390,{type:'rect', w:80, h:110, radius:18, fill:'#49647a'});
  shape(button.x,button.y,{type:'rect', w:button.w, h:button.h, radius:9, fill:buttonColor(lit)});
  line(paper, 18, [91,653], [151,536], [201,653]);
  line(mint, 25, [151,536], [151+37*reach,420]);
  circle(151+37*reach,353,47,paper);
  circle(172+37*reach,347,6,ink);
  line(paper, 15, [151+37*reach,420], [173+82*reach,498-38*reach], [x,y]);
  circle(x,y,handRadius,paper);
  if (captions[captionIndex]?.off === t) captionIndex++;
  const caption = captions[captionIndex];
  if (caption && caption.on <= t) drawCaption(caption);
  writeFileSync(join(directory, String(t).padStart(3,'0')+'.png'), canvas.toBuffer('image/png'));
}
console.log(JSON.stringify({node, platform: process.platform, arch: process.arch}));
