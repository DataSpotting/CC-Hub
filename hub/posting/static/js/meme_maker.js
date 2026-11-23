// The meme maker: a picture (a template, a library photo or a photo of your own) and its
// words, drawn in one of four layouts on a canvas in the browser. The finished
// meme joins the post as an ordinary photo, like the photo editor's output, so
// the server checks it like any upload and it can still be edited afterwards.
// Needs image_editor.js (loadBitmap, canvasOf, wrapLines).

const MEME_WIDTH = 1080;
const MAX_BOXES = 20;
const MAX_LAYERS = 12;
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

// The layout, then the free text boxes on top of it. A box's place and size are
// fractions of the finished meme, so they mean the same at any size.
function renderMeme(m) {
  const canvas = renderLayout(m);
  const ctx = canvas.getContext('2d');
  const font = MEME_FONTS[m.font] || MEME_FONTS.meme;
  // Pictures placed on the meme go over the layout and under the words, so a
  // caption always reads on top of a sticker. Drawn from the full-size bitmap.
  (m.layers || []).forEach(function (layer) {
    const w = layer.w * canvas.width;
    ctx.drawImage(layer.bitmap, layer.x * canvas.width, layer.y * canvas.height, w, w * layer.ratio);
  });
  (m.boxes || []).forEach(function (box) {
    const text = caps(box.text, m.caps);
    if (!text.trim()) return;
    const w = box.w * canvas.width, h = box.h * canvas.height;
    const fitted = fitWords(ctx, text, font, w, h, Math.max(14, Math.round(canvas.width * box.size / 100)));
    const height = fitted.lines.length * fitted.px * 1.15;
    drawLines(ctx, fitted, font, (box.x + box.w / 2) * canvas.width,
      box.y * canvas.height + (h - height) / 2, box.colour, box.outline);
  });
  return canvas;
}

function renderLayout(m) {
  const font = MEME_FONTS[m.font] || MEME_FONTS.meme;
  const W = MEME_WIDTH;
  if (m.layout === 'free') {
    const canvas = canvasOf(W, shapeHeight(m.picture, m.shape, W));
    drawCover(canvas.getContext('2d'), m.picture, 0, 0, canvas.width, canvas.height);
    return canvas;
  }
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
  const mm = {
    dialog: dialog, picture: null, picture2: null, pictureFile: null, onApply: null, frame: 0, made: 0,
    boxes: [], layers: [], active: -1, activeKind: 'box', page: 0, query: '', searchTimer: 0, browsed: false,
  };
  const overlay = $('mm-overlay');
  const stage = $('mm-stage');

  function state() {
    return {
      layout: $('mm-layout').value, shape: $('mm-shape').value, font: $('mm-font').value,
      caps: $('mm-caps').checked, colour: $('mm-colour').value,
      top: $('mm-top').value, bottom: $('mm-bottom').value,
      picture: mm.picture, picture2: mm.picture2, boxes: mm.boxes, layers: mm.layers,
    };
  }

  function relabel() {
    const layout = $('mm-layout').value;
    const labels = {
      classic: ['Top text', 'Bottom text'],
      caption: ['Caption above the picture', null],
      panels: ['First panel', 'Second panel'],
      poster: ['Title', 'Line underneath'],
      free: [null, null],
    }[layout];
    $('mm-top').closest('.field').hidden = !labels[0];
    if (labels[0]) $('mm-top-label').textContent = labels[0];
    $('mm-bottom-field').hidden = !labels[1];
    if (labels[1]) $('mm-bottom-label').textContent = labels[1];
    $('mm-second').hidden = layout !== 'panels';
    dialog.classList.toggle('mm-panels', layout === 'panels');
    $('mm-shape-field').hidden = layout === 'panels' || layout === 'poster';
    if (layout === 'free' && !mm.boxes.length) addBox();
    $('mm-colour-field').hidden = layout !== 'classic';
  }

  function draw() {
    cancelAnimationFrame(mm.frame);
    mm.frame = requestAnimationFrame(function () {
      $('mm-apply').disabled = !mm.picture;
      if ($('mm-apply-more')) $('mm-apply-more').disabled = !mm.picture;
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
      placeOverlay();
    });
  }

  // --- Free text boxes -------------------------------------------------------

  function addBox(text, at, typeNow) {
    const n = mm.boxes.length;
    mm.boxes.push(Object.assign({
      text: text || '', x: 0.1, y: Math.min(0.75, 0.1 + 0.2 * (n % 4)), w: 0.8, h: 0.18,
      size: 8, colour: '#ffffff', outline: true,
    }, at || {}));
    mm.active = mm.boxes.length - 1;
    mm.activeKind = 'box';
    renderBoxRows();
    draw();
    if (typeNow) requestAnimationFrame(function () { requestAnimationFrame(function () { editInPlace(mm.active); }); });
  }

  function setActive(index, kind) {
    mm.active = index;
    mm.activeKind = kind || 'box';
    overlay.querySelectorAll('.mm-box, .mm-layer').forEach(function (el) {
      el.classList.toggle('active', Number(el.dataset.index) === index && el.dataset.kind === mm.activeKind);
    });
    $('mm-boxes').querySelectorAll('.mm-box-row').forEach(function (el, i) {
      el.classList.toggle('active', mm.activeKind === 'box' && i === index);
    });
    $('mm-layers').querySelectorAll('.mm-box-row').forEach(function (el, i) {
      el.classList.toggle('active', mm.activeKind === 'layer' && i === index);
    });
  }

  // Each box's controls, built with elements: the words are the operator's.
  function renderBoxRows() {
    const list = $('mm-boxes');
    list.replaceChildren();
    mm.boxes.forEach(function (box, index) {
      const row = document.createElement('div');
      row.className = 'mm-box-row';
      const area = document.createElement('textarea');
      area.rows = 2;
      area.maxLength = 200;
      area.value = box.text;
      area.placeholder = 'Text box ' + (index + 1);
      area.setAttribute('aria-label', 'Text box ' + (index + 1));
      area.addEventListener('input', function () { box.text = area.value; draw(); });
      area.addEventListener('focus', function () { setActive(index, 'box'); });
      const tools = document.createElement('div');
      tools.className = 'mm-box-tools';
      const size = document.createElement('input');
      size.type = 'range'; size.min = 3; size.max = 16; size.value = box.size;
      size.setAttribute('aria-label', 'Largest size for box ' + (index + 1));
      size.addEventListener('input', function () { box.size = Number(size.value); draw(); });
      const colour = document.createElement('input');
      colour.type = 'color'; colour.value = box.colour;
      colour.setAttribute('aria-label', 'Colour of box ' + (index + 1));
      colour.addEventListener('input', function () { box.colour = colour.value; draw(); });
      const outlineLabel = document.createElement('label');
      const outline = document.createElement('input');
      outline.type = 'checkbox'; outline.checked = box.outline;
      outline.addEventListener('change', function () { box.outline = outline.checked; draw(); });
      outlineLabel.append(outline, ' outline');
      const remove = document.createElement('button');
      remove.type = 'button';
      remove.className = 'btn btn-sm btn-danger';
      remove.textContent = 'Remove';
      remove.addEventListener('click', function () {
        mm.boxes.splice(index, 1);
        mm.active = -1;
        renderBoxRows();
        draw();
      });
      const sizeLabel = document.createElement('span');
      sizeLabel.textContent = 'size';
      tools.append(sizeLabel, size, colour, outlineLabel, remove);
      row.append(area, tools);
      list.append(row);
    });
    setActive(mm.active, mm.activeKind);
  }

  // The boxes as outlines over the preview, to drag. Positions are fractions
  // of the canvas, so the overlay is laid exactly over it.
  function placeOverlay() {
    const r = canvas.getBoundingClientRect();
    const sr = stage.getBoundingClientRect();
    overlay.style.left = (r.left - sr.left) + 'px';
    overlay.style.top = (r.top - sr.top) + 'px';
    overlay.style.width = r.width + 'px';
    overlay.style.height = r.height + 'px';
    overlay.hidden = !mm.picture;
    overlay.replaceChildren();
    mm.layers.forEach(function (layer, index) {
      const el = document.createElement('div');
      el.className = 'mm-layer' + (mm.activeKind === 'layer' && index === mm.active ? ' active' : '');
      el.dataset.kind = 'layer';
      el.dataset.index = String(index);
      const h = layerHeight(layer);
      el.style.left = (layer.x * 100) + '%';
      el.style.top = (layer.y * 100) + '%';
      el.style.width = (layer.w * 100) + '%';
      el.style.height = (h * 100) + '%';
      const label = document.createElement('span');
      label.className = 'mm-box-label';
      label.textContent = 'image ' + (index + 1);
      const handle = document.createElement('span');
      handle.className = 'ie-handle';
      handle.dataset.resize = '1';
      el.append(label, handle);
      el.addEventListener('pointerdown', function (event) { startDrag(event, index, el, 'layer'); });
      overlay.append(el);
    });
    mm.boxes.forEach(function (box, index) {
      const el = document.createElement('div');
      el.className = 'mm-box' + (mm.activeKind === 'box' && index === mm.active ? ' active' : '');
      el.dataset.kind = 'box';
      el.dataset.index = String(index);
      el.style.left = (box.x * 100) + '%';
      el.style.top = (box.y * 100) + '%';
      el.style.width = (box.w * 100) + '%';
      el.style.height = (box.h * 100) + '%';
      const label = document.createElement('span');
      label.className = 'mm-box-label';
      label.textContent = String(index + 1);
      const handle = document.createElement('span');
      handle.className = 'ie-handle';
      handle.dataset.resize = '1';
      el.append(label, handle);
      if (!box.text.trim()) {
        // Says where the words go: a dashed outline alone does not say "type".
        const hint = document.createElement('span');
        hint.className = 'mm-box-hint';
        hint.textContent = 'Click to type';
        el.append(hint);
      }
      el.addEventListener('pointerdown', function (event) { startDrag(event, index, el, 'box'); });
      overlay.append(el);
    });
  }

  // A layer's height as a fraction of the canvas: its width in pixels times the
  // picture's own proportions, so it can never be stretched.
  function layerHeight(layer) {
    return (layer.w * canvas.width * layer.ratio) / Math.max(1, canvas.height);
  }

  let drag = null;
  function itemOf(kind, index) { return kind === 'layer' ? mm.layers[index] : mm.boxes[index]; }
  function startDrag(event, index, el, kind) {
    event.preventDefault();
    setActive(index, kind);
    el.setPointerCapture(event.pointerId);
    const r = overlay.getBoundingClientRect();
    drag = {
      index: index, kind: kind, el: el, resize: !!event.target.dataset.resize,
      x: event.clientX, y: event.clientY, w: r.width, h: r.height,
      start: Object.assign({}, itemOf(kind, index)), moved: false,
    };
    el.addEventListener('pointermove', moveDrag);
    el.addEventListener('pointerup', endDrag, { once: true });
  }
  function moveDrag(event) {
    if (!drag) return;
    const item = itemOf(drag.kind, drag.index), s = drag.start;
    const dx = (event.clientX - drag.x) / drag.w, dy = (event.clientY - drag.y) / drag.h;
    if (Math.abs(event.clientX - drag.x) + Math.abs(event.clientY - drag.y) > 4) drag.moved = true;
    if (drag.kind === 'layer') {
      // Proportional: the width follows the pointer, the height comes from the
      // picture, and it stays inside the canvas.
      const heightPerWidth = (canvas.width * item.ratio) / Math.max(1, canvas.height);
      if (drag.resize) {
        item.w = Math.min(Math.min(1 - s.x, (1 - s.y) / heightPerWidth), Math.max(0.05, s.w + dx));
      } else {
        item.x = Math.min(1 - item.w, Math.max(0, s.x + dx));
        item.y = Math.min(1 - item.w * heightPerWidth, Math.max(0, s.y + dy));
      }
      const h = layerHeight(item);
      drag.el.style.left = (item.x * 100) + '%';
      drag.el.style.top = (item.y * 100) + '%';
      drag.el.style.width = (item.w * 100) + '%';
      drag.el.style.height = (h * 100) + '%';
      return;
    }
    if (drag.resize) {
      item.w = Math.min(1 - s.x, Math.max(0.08, s.w + dx));
      item.h = Math.min(1 - s.y, Math.max(0.05, s.h + dy));
    } else {
      item.x = Math.min(1 - s.w, Math.max(0, s.x + dx));
      item.y = Math.min(1 - s.h, Math.max(0, s.y + dy));
    }
    drag.el.style.left = (item.x * 100) + '%';
    drag.el.style.top = (item.y * 100) + '%';
    drag.el.style.width = (item.w * 100) + '%';
    drag.el.style.height = (item.h * 100) + '%';
  }
  function endDrag() {
    const done = drag;
    if (drag) drag.el.removeEventListener('pointermove', moveDrag);
    drag = null;
    draw();
    if (done && done.kind === 'layer') {
      // The size slider follows a resize made on the picture.
      const slider = $('mm-layers').querySelectorAll('.mm-layer-size')[done.index];
      if (slider) slider.value = Math.round(mm.layers[done.index].w * 100);
      return;
    }
    // A click, not a drag: type into the box right there.
    if (done && !done.moved && !done.resize) editInPlace(done.index);
  }

  // Typing straight into a box on the picture. The editor sits over the box,
  // outside the overlay, because every redraw rebuilds the overlay's outlines.
  let inline = null;
  function editInPlace(index) {
    closeInline();
    const box = mm.boxes[index];
    if (!box) return;
    const area = document.createElement('textarea');
    area.className = 'mm-inline';
    area.maxLength = 200;
    area.value = box.text;
    area.placeholder = 'Type the words for box ' + (index + 1);
    area.setAttribute('aria-label', 'Words for text box ' + (index + 1));
    area.style.left = (parseFloat(overlay.style.left) + box.x * overlay.offsetWidth) + 'px';
    area.style.top = (parseFloat(overlay.style.top) + box.y * overlay.offsetHeight) + 'px';
    area.style.width = (box.w * overlay.offsetWidth) + 'px';
    area.style.height = Math.max(48, box.h * overlay.offsetHeight) + 'px';
    area.addEventListener('input', function () {
      box.text = area.value;
      const row = $('mm-boxes').querySelectorAll('.mm-box-row textarea')[index];
      if (row) row.value = area.value;
      draw();
    });
    area.addEventListener('keydown', function (event) {
      if (event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); closeInline(); }
    });
    area.addEventListener('blur', closeInline);
    stage.append(area);
    inline = area;
    setActive(index);
    area.focus();
  }
  function closeInline() {
    if (!inline) return;
    const area = inline;
    inline = null;
    area.remove();
    draw();
  }
  $('mm-add-box').addEventListener('click', function () { addBox('', null, true); });
  $('mm-add-text').addEventListener('click', function () {
    if (mm.boxes.length >= MAX_BOXES) { alert('That is the most text boxes a meme takes (' + MAX_BOXES + ').'); return; }
    addBox('', null, true);
  });

  // --- Pictures placed on the meme ------------------------------------------

  function renderLayerRows() {
    const list = $('mm-layers');
    list.replaceChildren();
    mm.layers.forEach(function (layer, index) {
      const row = document.createElement('div');
      row.className = 'mm-box-row';
      const head = document.createElement('div');
      head.className = 'mm-layer-head';
      const thumb = document.createElement('canvas');
      thumb.width = 40; thumb.height = Math.max(1, Math.round(40 * layer.ratio));
      thumb.getContext('2d').drawImage(layer.bitmap, 0, 0, thumb.width, thumb.height);
      thumb.className = 'mm-layer-thumb';
      const name = document.createElement('span');
      name.className = 'small';
      name.textContent = 'Image ' + (index + 1) + ' \u00b7 ' + (layer.name || 'picture');
      head.append(thumb, name);
      row.addEventListener('click', function () { setActive(index, 'layer'); });
      const tools = document.createElement('div');
      tools.className = 'mm-box-tools';
      const sizeLabel = document.createElement('span');
      sizeLabel.textContent = 'size';
      const size = document.createElement('input');
      size.type = 'range'; size.min = 5; size.max = 100; size.value = Math.round(layer.w * 100);
      size.className = 'mm-layer-size';
      size.setAttribute('aria-label', 'Size of image ' + (index + 1));
      size.addEventListener('input', function () {
        // Keep it on the canvas: grow from its corner, but no further than the edge.
        const heightPerWidth = (canvas.width * layer.ratio) / Math.max(1, canvas.height);
        layer.w = Math.min(Number(size.value) / 100, 1 - layer.x, (1 - layer.y) / heightPerWidth);
        draw();
      });
      const back = document.createElement('button');
      back.type = 'button'; back.className = 'btn btn-sm'; back.textContent = 'Send back';
      back.disabled = index === 0;
      back.addEventListener('click', function () { moveLayer(index, -1); });
      const forward = document.createElement('button');
      forward.type = 'button'; forward.className = 'btn btn-sm'; forward.textContent = 'Bring forward';
      forward.disabled = index === mm.layers.length - 1;
      forward.addEventListener('click', function () { moveLayer(index, 1); });
      const remove = document.createElement('button');
      remove.type = 'button'; remove.className = 'btn btn-sm btn-danger'; remove.textContent = 'Remove';
      remove.addEventListener('click', function () { removeLayer(index); });
      tools.append(sizeLabel, size, back, forward, remove);
      row.append(head, tools);
      list.append(row);
    });
    setActive(mm.active, mm.activeKind);
  }

  function moveLayer(index, by) {
    const to = index + by;
    if (to < 0 || to >= mm.layers.length) return;
    const [layer] = mm.layers.splice(index, 1);
    mm.layers.splice(to, 0, layer);
    mm.active = to; mm.activeKind = 'layer';
    renderLayerRows();
    draw();
  }

  function removeLayer(index) {
    mm.layers.splice(index, 1);
    mm.active = -1;
    renderLayerRows();
    draw();
  }

  async function addLayers(files) {
    for (const file of Array.from(files || [])) {
      if (mm.layers.length >= MAX_LAYERS) { alert('That is the most pictures a meme takes (' + MAX_LAYERS + ').'); break; }
      try {
        const bitmap = await loadBitmap(file);
        const n = mm.layers.length;
        const ratio = bitmap.height / bitmap.width;
        const w = 0.4;
        // Centred, then nudged a little for each one added so they do not hide each other.
        const heightPerWidth = (MEME_WIDTH * ratio) / Math.max(1, canvas.height > 1 ? canvas.height : MEME_WIDTH);
        mm.layers.push({
          bitmap: bitmap, name: (file.name || 'picture').replace(/\.[a-z0-9]+$/i, '').slice(0, 40), ratio: ratio, w: w,
          x: Math.min(1 - w, 0.3 + 0.04 * n),
          y: Math.max(0, Math.min(1 - w * heightPerWidth, 0.5 - (w * heightPerWidth) / 2 + 0.04 * n)),
        });
        mm.active = mm.layers.length - 1; mm.activeKind = 'layer';
      } catch (err) {
        alert('That picture could not be opened.');
      }
    }
    renderLayerRows();
    draw();
  }
  function chooseLayerFile() { $('mm-layer-file').click(); }
  $('mm-add-image').addEventListener('click', chooseLayerFile);
  $('mm-add-layer').addEventListener('click', chooseLayerFile);
  $('mm-layer-file').addEventListener('change', function () {
    addLayers(this.files);
    this.value = '';
  });
  $('mm-add-layer-lib').addEventListener('click', function () {
    if (typeof openLibraryPicker !== 'function') return;
    openLibraryPicker(function (files) { addLayers(files); }, { max: Math.max(1, MAX_LAYERS - mm.layers.length) });
  });

  // Delete removes the selected outline, but never while typing in a field.
  dialog.addEventListener('keydown', function (event) {
    if (event.key !== 'Delete' && event.key !== 'Backspace') return;
    const target = event.target;
    if (target && (target.tagName === 'TEXTAREA' || target.tagName === 'INPUT' || target.tagName === 'SELECT')) return;
    if (mm.active < 0) return;
    event.preventDefault();
    if (mm.activeKind === 'layer') { removeLayer(mm.active); return; }
    mm.boxes.splice(mm.active, 1);
    mm.active = -1;
    renderBoxRows();
    draw();
  });
  window.addEventListener('resize', function () { if (dialog.open) placeOverlay(); });

  // --- Browsing Imgflip and Memegen ------------------------------------------

  function showTab(which) {
    const browse = which === 'browse';
    $('mm-browse').hidden = !browse;
    $('mm-mine').hidden = browse;
    $('mm-tab-browse').setAttribute('aria-selected', String(browse));
    $('mm-tab-mine').setAttribute('aria-selected', String(!browse));
    if (browse && !mm.browsed) browse_(true);
  }
  $('mm-tab-browse').addEventListener('click', function () { showTab('browse'); });
  $('mm-tab-mine').addEventListener('click', function () { showTab('mine'); });

  async function browse_(fresh) {
    mm.browsed = true;
    if (fresh) { mm.page = 0; $('mm-results').replaceChildren(); }
    const status = $('mm-browse-status');
    status.textContent = 'Loading…';
    let data;
    try {
      const response = await fetch('/api/memes/catalog?q=' + encodeURIComponent(mm.query) + '&page=' + mm.page,
        { headers: { 'Accept': 'application/json' } });
      data = await response.json();
      if (!response.ok) throw new Error(data.error || response.status);
    } catch (err) {
      status.textContent = 'Templates could not be loaded. Use your own below, or try again.';
      return;
    }
    data.templates.forEach(function (t) { $('mm-results').append(catalogTile(t)); });
    const problems = (data.errors || []).length ? ' (' + data.errors.join('; ') + ')' : '';
    status.textContent = data.total ? data.total + ' template' + (data.total === 1 ? '' : 's') + problems : 'Nothing matches' + problems + '.';
    $('mm-more').hidden = !data.more;
  }

  function catalogTile(t) {
    const item = document.createElement('div');
    item.className = 'mm-template';
    const pick = document.createElement('button');
    pick.type = 'button';
    pick.title = t.name + ' (' + t.source + ', ' + t.boxes + ' text box' + (t.boxes === 1 ? '' : 'es') + ')';
    const img = document.createElement('img');
    img.src = t.thumb;
    img.alt = t.name;
    img.loading = 'lazy';
    img.referrerPolicy = 'no-referrer';
    const label = document.createElement('span');
    label.textContent = t.name;
    pick.append(img, label);
    pick.addEventListener('click', function () { useCatalog(t, 1); });
    const second = document.createElement('button');
    second.type = 'button';
    second.className = 'btn btn-sm mm-as-second';
    second.textContent = '2nd';
    second.title = 'Use as the second panel';
    second.addEventListener('click', function () { useCatalog(t, 2); });
    item.append(pick, second);
    return item;
  }

  async function useCatalog(t, which) {
    const status = $('mm-browse-status');
    status.textContent = 'Fetching ' + t.name + '…';
    const response = await fetch(t.image);
    if (!response.ok) {
      const data = await response.json().catch(function () { return {}; });
      status.textContent = data.error || 'That template could not be fetched.';
      return;
    }
    const blob = await response.blob();
    await usePicture(new File([blob], t.name + '.jpg', { type: blob.type }), which);
    status.textContent = t.name + ' (' + t.source + ')';
    // A template made for labels in several places gets a box for each,
    // ready to drag where they go. Two boxes is the classic top and bottom.
    if (which === 1 && t.boxes > 2 && !mm.boxes.some(function (b) { return b.text.trim(); })) {
      mm.boxes = [];
      $('mm-layout').value = 'free';
      for (let i = 0; i < t.boxes; i++) addBox('', { y: Math.min(0.8, 0.05 + i * (0.85 / t.boxes)), h: Math.min(0.18, 0.85 / t.boxes) });
      relabel();
      draw();
    }
  }

  // --- Ideas from Ollama on the PC: a template and its two captions -----------
  // Built with elements and textContent: the captions are model output.

  function ideaTile(idea) {
    const item = document.createElement('div');
    item.className = 'mm-idea';
    const img = document.createElement('img');
    img.src = idea.template.thumb;
    img.alt = idea.template.name;
    img.loading = 'lazy';
    img.referrerPolicy = 'no-referrer';
    const words = document.createElement('div');
    const name = document.createElement('strong');
    name.textContent = idea.template.name;
    const top = document.createElement('div');
    top.textContent = idea.top ? 'Top: ' + idea.top : '';
    const bottom = document.createElement('div');
    bottom.textContent = idea.bottom ? 'Bottom: ' + idea.bottom : '';
    const use = document.createElement('button');
    use.type = 'button';
    use.className = 'btn btn-sm';
    use.textContent = 'Use this';
    use.addEventListener('click', async function () {
      $('mm-layout').value = 'classic';
      await useCatalog(idea.template, 1);
      $('mm-top').value = idea.top;
      $('mm-bottom').value = idea.bottom;
      ['mm-layout', 'mm-top', 'mm-bottom'].forEach(function (id) {
        $(id).dispatchEvent(new Event(id === 'mm-layout' ? 'change' : 'input', { bubbles: true }));
      });
      draw();
    });
    words.append(name, top, bottom, use);
    item.append(img, words);
    return item;
  }

  if ($('mm-ideas-go')) {
    $('mm-ideas').addEventListener('toggle', function () {
      const box = $('mm-ideas-text');
      const post = document.getElementById('custom_text');
      if (this.open && !box.value.trim() && post) box.value = post.value;
    });
    $('mm-ideas-go').addEventListener('click', async function () {
      const button = this;
      const status = $('mm-ideas-status');
      button.disabled = true;
      status.textContent = 'Thinking… a big model can take a minute.';
      try {
        const response = await fetch('/api/memes/ideas', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ text: $('mm-ideas-text').value }),
        });
        const data = await response.json();
        if (!response.ok) { status.textContent = data.error || 'That did not work.'; return; }
        $('mm-ideas-list').replaceChildren.apply($('mm-ideas-list'), data.ideas.map(ideaTile));
        status.textContent = 'From ' + data.model + '. Use one, change the words, or ask again.';
      } catch (err) {
        status.textContent = 'That did not work: ' + err;
      } finally {
        button.disabled = false;
      }
    });
  }

  $('mm-search').addEventListener('input', function () {
    clearTimeout(mm.searchTimer);
    const value = this.value;
    mm.searchTimer = setTimeout(function () { mm.query = value.trim(); browse_(true); }, 300);
  });
  $('mm-more').addEventListener('click', function () { mm.page += 1; browse_(false); });

  async function usePicture(file, which) {
    try {
      const bitmap = await loadBitmap(file);
      if (which === 2) mm.picture2 = bitmap; else { mm.picture = bitmap; mm.pictureFile = file; }
      draw();
    } catch (err) {
      alert('That picture could not be opened.');
    }
  }

  async function useLibraryPhoto(photo, which) {
    const response = await fetch(photo.url);
    if (!response.ok) { alert('That photo could not be loaded.'); return; }
    const blob = await response.blob();
    await usePicture(new File([blob], photo.name + '.jpg', { type: blob.type }), which);
    fetch('/api/library/' + photo.id + '/used', { method: 'POST', headers: { 'Accept': 'application/json' } })
      .catch(function () {});
  }

  // The library's photos, as buttons built with elements: a name is whatever
  // the operator typed. Deleting is done on the Library page.
  async function loadTemplates(fresh) {
    const grid = $('mm-templates');
    if (fresh !== false) { mm.libPage = 0; grid.replaceChildren(); }
    let data = { photos: [], total: 0, more: false };
    try {
      const response = await fetch('/api/library?q=' + encodeURIComponent(mm.libQuery || '') + '&page=' + (mm.libPage || 0),
        { headers: { 'Accept': 'application/json' } });
      if (response.ok) data = await response.json();
    } catch (err) { /* shown as none */ }
    $('mm-no-templates').hidden = data.total > 0 || !!mm.libQuery;
    $('mm-lib-more').hidden = !data.more;
    data.photos.forEach(function (photo) {
      const item = document.createElement('div');
      item.className = 'mm-template';
      const pick = document.createElement('button');
      pick.type = 'button';
      pick.title = 'Use ' + photo.name;
      const img = document.createElement('img');
      img.src = photo.url;
      img.alt = photo.name;
      img.loading = 'lazy';
      const label = document.createElement('span');
      label.textContent = photo.name;
      pick.append(img, label);
      pick.addEventListener('click', function () { useLibraryPhoto(photo, 1); });
      const second = document.createElement('button');
      second.type = 'button';
      second.className = 'btn btn-sm mm-as-second';
      second.textContent = '2nd';
      second.title = 'Use as the second panel';
      second.addEventListener('click', function () { useLibraryPhoto(photo, 2); });
      item.append(pick, second);
      grid.append(item);
    });
  }
  $('mm-lib-search').addEventListener('input', function () {
    clearTimeout(mm.libTimer);
    const value = this.value;
    mm.libTimer = setTimeout(function () { mm.libQuery = value.trim(); loadTemplates(true); }, 300);
  });
  $('mm-lib-more').addEventListener('click', function () { mm.libPage = (mm.libPage || 0) + 1; loadTemplates(false); });

  $('mm-photo').addEventListener('change', function () { if (this.files[0]) usePicture(this.files[0], 1); });
  $('mm-photo2').addEventListener('change', function () { if (this.files[0]) usePicture(this.files[0], 2); });
  $('mm-save-template').addEventListener('click', async function () {
    if (!mm.pictureFile) { alert('Choose a picture first.'); return; }
    const name = prompt('Name it in the library:', (mm.pictureFile.name || 'Meme picture').replace(/\.[a-z0-9]+$/i, '').slice(0, 120));
    if (name === null) return;
    const body = new FormData();
    body.append('photos', mm.pictureFile);
    body.append('name', name);
    $('mm-save-status').textContent = 'Saving…';
    const response = await fetch('/api/library', { method: 'POST', body: body, headers: { 'Accept': 'application/json' } });
    const data = await response.json().catch(function () { return {}; });
    if (!response.ok) { $('mm-save-status').textContent = ''; alert(data.error || 'Could not save it.'); return; }
    $('mm-save-status').textContent = data.message || 'Saved.';
    loadTemplates(true);
  });
  ['mm-layout', 'mm-shape', 'mm-font', 'mm-caps', 'mm-colour', 'mm-top', 'mm-bottom'].forEach(function (id) {
    $(id).addEventListener('input', function () { relabel(); draw(); });
    $(id).addEventListener('change', function () { relabel(); draw(); });
  });
  $('mm-cancel').addEventListener('click', function () { dialog.close(); });
  // "Add to the post" hands the meme over and closes. "Add, then make another"
  // hands it over and stays open with the picture and words as they are, so the
  // next meme is a tweak away; onApply is told (second argument) that more are coming.
  async function finish(button, more) {
    const buttons = [$('mm-apply'), $('mm-apply-more')].filter(Boolean);
    buttons.forEach(function (b) { b.disabled = true; });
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
      mm.sent = (mm.sent || 0) + 1;
      const file = new File([blob], 'meme-' + Date.now().toString(36) + '.jpg', { type: 'image/jpeg' });
      const done = mm.onApply;
      if (!more) dialog.close();
      if (done) done(file, more);
      const note = $('mm-sent');
      if (note) note.textContent = more ? mm.sent + ' added so far. Change it and add another, or close the maker.' : '';
    } finally {
      buttons.forEach(function (b) { b.disabled = !mm.picture; });
    }
  }
  $('mm-apply').addEventListener('click', function () { finish(this, false); });
  if ($('mm-apply-more')) $('mm-apply-more').addEventListener('click', function () { finish(this, true); });

  mm.open = function (onApply, options) {
    mm.onApply = onApply;
    mm.sent = 0;
    if ($('mm-sent')) $('mm-sent').textContent = '';
    // A caption handed over by the curator, where nothing is typed yet.
    if (options && options.top && !$('mm-top').value.trim()) $('mm-top').value = options.top;
    relabel();
    loadTemplates();
    showTab($('mm-browse').hidden ? 'mine' : 'browse');
    dialog.showModal();
    if (document.fonts) document.fonts.load('40px "Meme Anton"').then(draw, draw); else draw();
  };
  memeMaker = mm;
  return mm;
}

function openMemeMaker(onApply, options) {
  const mm = initMemeMaker();
  if (!mm) return false;
  mm.open(onApply, options);
  return true;
}
