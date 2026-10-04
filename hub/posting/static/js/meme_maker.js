// The meme maker: a picture (a saved template or a photo of your own) and its
// words, drawn in one of four layouts on a canvas in the browser. The finished
// meme joins the post as an ordinary photo, like the photo editor's output, so
// the server checks it like any upload and it can still be edited afterwards.
// Needs image_editor.js (loadBitmap, canvasOf, wrapLines).

const MEME_WIDTH = 1080;
const MEME_FONTS = {
  meme: function (px) { return px + 'px "Meme Anton", Impact, "Arial Narrow", sans-serif'; },
  sans: function (px) { return 'bold ' + px + 'px system-ui, -apple-system, "Segoe UI", Arial, sans-serif'; },
  serif: function (px) { return 'bold ' + px + 'px "IE DejaVu Serif", Georgia, serif'; },
};

// The largest size, from `start` down, at which `text` fits the box.
function fitWords(ctx, text, font, maxW, maxH, start) {
  for (let px = start; px >= 14; px -= 2) {
    ctx.font = font(px);
    const lines = wrapLines(ctx, text, maxW);
    const widest = Math.max.apply(null, lines.map(function (l) { return ctx.measureText(l).width; }));
    if (lines.length * px * 1.15 <= maxH && widest <= maxW) return { px: px, lines: lines };
  }
  ctx.font = font(14);
  return { px: 14, lines: wrapLines(ctx, text, maxW) };
}

function drawLines(ctx, fitted, font, cx, top, colour, outline) {
  ctx.font = font(fitted.px);
  ctx.textAlign = 'center';
  ctx.textBaseline = 'middle';
  fitted.lines.forEach(function (line, i) {
    const y = top + fitted.px * 1.15 * (i + 0.5);
    if (outline) {
      ctx.lineJoin = 'round';
      ctx.lineWidth = Math.max(2, fitted.px * 0.16);
      ctx.strokeStyle = '#000';
      ctx.strokeText(line, cx, y);
    }
    ctx.fillStyle = colour;
    ctx.fillText(line, cx, y);
  });
  return fitted.lines.length * fitted.px * 1.15;
}

// Draw `bitmap` to fill the box, cropping the overflow from the middle.
function drawCover(ctx, bitmap, x, y, w, h) {
  const scale = Math.max(w / bitmap.width, h / bitmap.height);
  const sw = w / scale, sh = h / scale;
  ctx.drawImage(bitmap, (bitmap.width - sw) / 2, (bitmap.height - sh) / 2, sw, sh, x, y, w, h);
}

function shapeHeight(bitmap, shape, width) {
  if (shape === 'square') return width;
  if (shape === 'portrait') return Math.round(width * 1.25);
  return Math.round(width * bitmap.height / bitmap.width);
}

function caps(text, on) { return on ? (text || '').toUpperCase() : (text || ''); }

function renderMeme(m) {
  const font = MEME_FONTS[m.font] || MEME_FONTS.meme;
  const W = MEME_WIDTH;
  if (m.layout === 'classic') {
    const H = shapeHeight(m.picture, m.shape, W);
    const canvas = canvasOf(W, H);
    const ctx = canvas.getContext('2d');
    drawCover(ctx, m.picture, 0, 0, W, H);
    const boxW = W * 0.92, boxH = H * 0.26;
    if (m.top.trim()) {
      const fitted = fitWords(ctx, caps(m.top, m.caps), font, boxW, boxH, Math.round(W * 0.11));
      drawLines(ctx, fitted, font, W / 2, H * 0.025, m.colour, true);
    }
    if (m.bottom.trim()) {
      const fitted = fitWords(ctx, caps(m.bottom, m.caps), font, boxW, boxH, Math.round(W * 0.11));
      const height = fitted.lines.length * fitted.px * 1.15;
      drawLines(ctx, fitted, font, W / 2, H * 0.975 - height, m.colour, true);
    }
    return canvas;
  }
  if (m.layout === 'caption') {
    const imageH = shapeHeight(m.picture, m.shape, W);
    const probe = canvasOf(1, 1).getContext('2d');
    const pad = W * 0.05;
    const fitted = fitWords(probe, caps(m.top, m.caps), font, W - 2 * pad, imageH, Math.round(W * 0.065));
    const bandH = m.top.trim() ? Math.round(fitted.lines.length * fitted.px * 1.15 + 2 * pad) : 0;
    const canvas = canvasOf(W, bandH + imageH);
    const ctx = canvas.getContext('2d');
    ctx.fillStyle = '#ffffff';
    ctx.fillRect(0, 0, W, bandH);
    if (bandH) drawLines(ctx, fitted, font, W / 2, pad, '#111111', false);
    drawCover(ctx, m.picture, 0, bandH, W, imageH);
    return canvas;
  }
  if (m.layout === 'panels') {
    const cell = W / 2;
    const canvas = canvasOf(W, W);
    const ctx = canvas.getContext('2d');
    ctx.fillStyle = '#ffffff';
    ctx.fillRect(0, 0, W, W);
    [[m.picture, m.top], [m.picture2 || m.picture, m.bottom]].forEach(function (row, i) {
      const y = i * cell;
      drawCover(ctx, row[0], cell, y, cell, cell);
      const text = caps(row[1], m.caps);
      if (text.trim()) {
        const fitted = fitWords(ctx, text, font, cell * 0.86, cell * 0.86, Math.round(W * 0.07));
        const height = fitted.lines.length * fitted.px * 1.15;
        drawLines(ctx, fitted, font, cell / 2, y + (cell - height) / 2, '#111111', false);
      }
    });
    ctx.fillStyle = '#dddddd';
    ctx.fillRect(0, cell - 1, W, 2);
    ctx.fillRect(cell - 1, 0, 2, W);
    return canvas;
  }
  // Poster: the picture framed on black, a big title and a line underneath.
  const margin = W * 0.09;
  const imageW = W - 2 * margin;
  const imageH = Math.round(imageW * Math.min(1.25, m.picture.height / m.picture.width));
  const probe = canvasOf(1, 1).getContext('2d');
  const titleFont = MEME_FONTS.serif;
  const title = fitWords(probe, (m.top || '').toUpperCase(), titleFont, imageW, W * 0.2, Math.round(W * 0.085));
  const line = fitWords(probe, m.bottom || '', MEME_FONTS.sans, imageW, W * 0.15, Math.round(W * 0.035));
  const titleH = m.top.trim() ? title.lines.length * title.px * 1.15 : 0;
  const lineH = m.bottom.trim() ? line.lines.length * line.px * 1.15 : 0;
  const H = Math.round(margin + imageH + margin * 0.6 + titleH + margin * 0.25 + lineH + margin * 0.8);
  const canvas = canvasOf(W, H);
  const ctx = canvas.getContext('2d');
  ctx.fillStyle = '#000000';
  ctx.fillRect(0, 0, W, H);
  const frame = Math.max(3, W * 0.004);
  ctx.fillStyle = '#ffffff';
  ctx.fillRect(margin - frame * 2, margin - frame * 2, imageW + frame * 4, imageH + frame * 4);
  ctx.fillStyle = '#000000';
  ctx.fillRect(margin - frame, margin - frame, imageW + frame * 2, imageH + frame * 2);
  drawCover(ctx, m.picture, margin, margin, imageW, imageH);
  let y = margin + imageH + margin * 0.6;
  if (titleH) y += drawLines(ctx, title, titleFont, W / 2, y, '#ffffff', false) + margin * 0.25;
  if (lineH) drawLines(ctx, line, MEME_FONTS.sans, W / 2, y, '#dddddd', false);
  return canvas;
}

let memeMaker = null;

function initMemeMaker() {
  const dialog = document.getElementById('meme-maker');
  if (!dialog || memeMaker) return memeMaker;
  const $ = function (id) { return document.getElementById(id); };
  const canvas = $('mm-canvas');
  const mm = { dialog: dialog, picture: null, picture2: null, pictureFile: null, onApply: null, frame: 0, made: 0 };

  function state() {
    return {
      layout: $('mm-layout').value, shape: $('mm-shape').value, font: $('mm-font').value,
      caps: $('mm-caps').checked, colour: $('mm-colour').value,
      top: $('mm-top').value, bottom: $('mm-bottom').value,
      picture: mm.picture, picture2: mm.picture2,
    };
  }

  function relabel() {
    const layout = $('mm-layout').value;
    const labels = {
      classic: ['Top text', 'Bottom text'],
      caption: ['Caption above the picture', null],
      panels: ['First panel', 'Second panel'],
      poster: ['Title', 'Line underneath'],
    }[layout];
    $('mm-top-label').textContent = labels[0];
    $('mm-bottom-field').hidden = !labels[1];
    if (labels[1]) $('mm-bottom-label').textContent = labels[1];
    $('mm-second').hidden = layout !== 'panels';
    dialog.classList.toggle('mm-panels', layout === 'panels');
    $('mm-shape-field').hidden = layout === 'panels' || layout === 'poster';
    $('mm-colour-field').hidden = layout !== 'classic';
  }

  function draw() {
    cancelAnimationFrame(mm.frame);
    mm.frame = requestAnimationFrame(function () {
      $('mm-apply').disabled = !mm.picture;
      if (!mm.picture) {
        canvas.width = 1; canvas.height = 1;
        $('mm-empty').hidden = false;
        return;
      }
      $('mm-empty').hidden = true;
      const out = renderMeme(state());
      canvas.width = out.width;
      canvas.height = out.height;
      canvas.getContext('2d').drawImage(out, 0, 0);
    });
  }

  async function usePicture(file, which) {
    try {
      const bitmap = await loadBitmap(file);
      if (which === 2) mm.picture2 = bitmap; else { mm.picture = bitmap; mm.pictureFile = file; }
      draw();
    } catch (err) {
      alert('That picture could not be opened.');
    }
  }

  async function useTemplate(template, which) {
    const response = await fetch(template.url);
    if (!response.ok) { alert('That template could not be loaded.'); return; }
    const blob = await response.blob();
    await usePicture(new File([blob], template.name + '.jpg', { type: blob.type }), which);
  }

  // The saved templates, as buttons built with elements: a name is whatever
  // the operator typed.
  async function loadTemplates() {
    const grid = $('mm-templates');
    grid.replaceChildren();
    let data = { templates: [] };
    try {
      const response = await fetch('/api/memes/templates', { headers: { 'Accept': 'application/json' } });
      if (response.ok) data = await response.json();
    } catch (err) { /* shown as none */ }
    $('mm-no-templates').hidden = data.templates.length > 0;
    data.templates.forEach(function (template) {
      const item = document.createElement('div');
      item.className = 'mm-template';
      const pick = document.createElement('button');
      pick.type = 'button';
      pick.title = 'Use ' + template.name;
      const img = document.createElement('img');
      img.src = template.url;
      img.alt = template.name;
      img.loading = 'lazy';
      const label = document.createElement('span');
      label.textContent = template.name;
      pick.append(img, label);
      pick.addEventListener('click', function () { useTemplate(template, 1); });
      const second = document.createElement('button');
      second.type = 'button';
      second.className = 'btn btn-sm mm-as-second';
      second.textContent = '2nd';
      second.title = 'Use as the second panel';
      second.addEventListener('click', function () { useTemplate(template, 2); });
      const remove = document.createElement('button');
      remove.type = 'button';
      remove.className = 'btn btn-sm btn-danger';
      remove.textContent = '×';
      remove.setAttribute('aria-label', 'Delete template ' + template.name);
      remove.addEventListener('click', async function () {
        if (!confirm('Delete the template "' + template.name + '"? Memes already made are not affected.')) return;
        const r = await fetch('/api/memes/templates/' + template.id + '/delete', { method: 'POST', headers: { 'Accept': 'application/json' } });
        if (r.ok) loadTemplates(); else alert('Could not delete it.');
      });
      item.append(pick, second, remove);
      grid.append(item);
    });
  }

  $('mm-photo').addEventListener('change', function () { if (this.files[0]) usePicture(this.files[0], 1); });
  $('mm-photo2').addEventListener('change', function () { if (this.files[0]) usePicture(this.files[0], 2); });
  $('mm-save-template').addEventListener('click', async function () {
    if (!mm.pictureFile) { alert('Choose a picture first.'); return; }
    const name = prompt('Name this template:', ($('mm-top').value || 'Template').slice(0, 60));
    if (name === null) return;
    const body = new FormData();
    body.append('image', mm.pictureFile);
    body.append('name', name);
    const response = await fetch('/api/memes/templates', { method: 'POST', body: body, headers: { 'Accept': 'application/json' } });
    const data = await response.json().catch(function () { return {}; });
    if (!response.ok) { alert(data.error || 'Could not save the template.'); return; }
    loadTemplates();
  });
  ['mm-layout', 'mm-shape', 'mm-font', 'mm-caps', 'mm-colour', 'mm-top', 'mm-bottom'].forEach(function (id) {
    $(id).addEventListener('input', function () { relabel(); draw(); });
    $(id).addEventListener('change', function () { relabel(); draw(); });
  });
  $('mm-cancel').addEventListener('click', function () { dialog.close(); });
  $('mm-apply').addEventListener('click', async function () {
    const button = this;
    button.disabled = true;
    try {
      if (document.fonts) {
        await Promise.all([
          document.fonts.load('40px "Meme Anton"'),
          document.fonts.load('bold 40px "IE DejaVu Serif"'),
        ]).catch(function () {});
      }
      const out = renderMeme(state());
      const blob = await new Promise(function (resolve) { out.toBlob(resolve, 'image/jpeg', 0.92); });
      mm.made += 1;
      const file = new File([blob], 'meme-' + Date.now().toString(36) + '.jpg', { type: 'image/jpeg' });
      const done = mm.onApply;
      dialog.close();
      if (done) done(file);
    } finally {
      button.disabled = false;
    }
  });

  mm.open = function (onApply) {
    mm.onApply = onApply;
    relabel();
    loadTemplates();
    dialog.showModal();
    if (document.fonts) document.fonts.load('40px "Meme Anton"').then(draw, draw); else draw();
  };
  memeMaker = mm;
  return mm;
}

function openMemeMaker(onApply) {
  const mm = initMemeMaker();
  if (!mm) return false;
  mm.open(onApply);
  return true;
}
