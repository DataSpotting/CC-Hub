// The photo editor: crop, turn, light and colour, words and a border, all in
// the browser. One function, composite(), draws both the preview (small) and
// the photo that is kept (up to OUTPUT_MAX_SIDE), so the two cannot drift.
// Light and colour are done pixel by pixel rather than with canvas filters,
// which not every browser has, so an edit comes out the same everywhere.
// Edits never stack: the editor always starts from the original photo and the
// settings last used on it, kept per edited file in `editHistory`.

const OUTPUT_MAX_SIDE = 2048; // the server keeps no more than this (POST_IMAGE_MAX_SIDE)
const PREVIEW_MAX_SIDE = 900;
const CARD_FONT = 'IE DejaVu Serif';

const editHistory = new WeakMap(); // edited File -> { original: File, state }

function defaultEditState() {
  return {
    aspect: 'original', crop: { x: 0, y: 0, w: 1, h: 1 }, rotate: 0, flip: false,
    brightness: 0, contrast: 0, saturation: 0, warmth: 0, blur: 0,
    text: '', textPos: 'bottom', textSize: 7, font: 'sans', colour: '#ffffff',
    outline: true, band: false, border: 0, borderColour: '#ffffff',
  };
}

async function loadBitmap(file) {
  if (typeof createImageBitmap === 'function') {
    try { return await createImageBitmap(file, { imageOrientation: 'from-image' }); } catch (err) { /* fall back below */ }
  }
  const url = URL.createObjectURL(file);
  try {
    const img = new Image();
    img.src = url;
    await img.decode();
    return img;
  } finally {
    URL.revokeObjectURL(url);
  }
}

function orientedSize(bitmap, state) {
  const w = bitmap.width, h = bitmap.height;
  return state.rotate % 180 === 0 ? { w: w, h: h } : { w: h, h: w };
}

// The largest centred box of the chosen shape inside the turned photo.
function fitCrop(bitmap, state) {
  const size = orientedSize(bitmap, state);
  const ratio = Number(state.aspect);
  if (!ratio) return { x: 0, y: 0, w: 1, h: 1 };
  let w = 1, h = (size.w / ratio) / size.h;
  if (h > 1) { h = 1; w = (size.h * ratio) / size.w; }
  return { x: (1 - w) / 2, y: (1 - h) / 2, w: w, h: h };
}

function canvasOf(w, h) {
  const c = document.createElement('canvas');
  c.width = Math.max(1, Math.round(w));
  c.height = Math.max(1, Math.round(h));
  return c;
}

function clampByte(v) { return v < 0 ? 0 : v > 255 ? 255 : v; }

function adjustPixels(canvas, state) {
  const { brightness, contrast, saturation, warmth } = state;
  if (!brightness && !contrast && !saturation && !warmth) return;
  const ctx = canvas.getContext('2d');
  const image = ctx.getImageData(0, 0, canvas.width, canvas.height);
  const d = image.data;
  const bright = 1 + brightness / 160;
  const c = contrast * 1.28;
  const cf = (259 * (c + 255)) / (255 * (259 - c));
  const sat = 1 + saturation / 100;
  const warm = warmth * 0.35;
  // Brightness and contrast are the same for every pixel: one table.
  const lut = new Float32Array(256);
  for (let i = 0; i < 256; i++) lut[i] = cf * (i * bright - 128) + 128;
  for (let i = 0; i < d.length; i += 4) {
    let r = lut[d[i]] + warm, g = lut[d[i + 1]], b = lut[d[i + 2]] - warm;
    if (saturation) {
      const grey = 0.299 * r + 0.587 * g + 0.114 * b;
      r = grey + (r - grey) * sat; g = grey + (g - grey) * sat; b = grey + (b - grey) * sat;
    }
    d[i] = clampByte(r); d[i + 1] = clampByte(g); d[i + 2] = clampByte(b);
  }
  ctx.putImageData(image, 0, 0);
}

// A cheap, browser-independent blur: shrink and grow back, a few times.
function blurCanvas(canvas, amount) {
  if (!amount) return canvas;
  const factor = 1 + amount / 2.5;
  const small = canvasOf(canvas.width / factor, canvas.height / factor);
  const sctx = small.getContext('2d');
  sctx.imageSmoothingQuality = 'high';
  sctx.drawImage(canvas, 0, 0, small.width, small.height);
  const out = canvasOf(canvas.width, canvas.height);
  const octx = out.getContext('2d');
  octx.imageSmoothingQuality = 'high';
  octx.drawImage(small, 0, 0, out.width, out.height);
  return out;
}

function wrapLines(ctx, text, maxWidth) {
  const lines = [];
  text.split('\n').forEach(function (paragraph) {
    let line = '';
    paragraph.split(/\s+/).filter(Boolean).forEach(function (word) {
      const candidate = line ? line + ' ' + word : word;
      if (line && ctx.measureText(candidate).width > maxWidth) { lines.push(line); line = word; } else { line = candidate; }
    });
    lines.push(line);
  });
  return lines;
}

function drawWords(canvas, state) {
  const text = (state.text || '').trim();
  if (!text) return;
  const ctx = canvas.getContext('2d');
  const size = Math.max(10, canvas.width * state.textSize / 100);
  ctx.font = state.font === 'serif'
    ? 'bold ' + size + 'px "' + CARD_FONT + '", Georgia, serif'
    : 'bold ' + size + 'px system-ui, -apple-system, "Segoe UI", Arial, sans-serif';
  ctx.textAlign = 'center';
  ctx.textBaseline = 'middle';
  const lines = wrapLines(ctx, text, canvas.width * 0.9);
  const lineHeight = size * 1.2;
  const block = lines.length * lineHeight;
  const margin = canvas.height * 0.06;
  let top = state.textPos === 'top' ? margin
    : state.textPos === 'middle' ? (canvas.height - block) / 2
      : canvas.height - margin - block;
  top = Math.max(0, top);
  if (state.band) {
    ctx.fillStyle = 'rgba(0, 0, 0, 0.45)';
    ctx.fillRect(0, top - size * 0.35, canvas.width, block + size * 0.7);
  }
  lines.forEach(function (line, i) {
    const y = top + lineHeight * (i + 0.5);
    if (state.outline) {
      ctx.lineJoin = 'round';
      ctx.lineWidth = size * 0.14;
      ctx.strokeStyle = 'rgba(0, 0, 0, 0.85)';
      ctx.strokeText(line, canvas.width / 2, y);
    }
    ctx.fillStyle = state.colour;
    ctx.fillText(line, canvas.width / 2, y);
  });
}

// The photo as edited, its long side at most maxSide. With whole=true the
// crop is ignored and the words and border left off: the crop view.
function composite(bitmap, state, maxSide, whole) {
  const size = orientedSize(bitmap, state);
  const crop = whole ? { x: 0, y: 0, w: 1, h: 1 } : state.crop;
  const cropW = crop.w * size.w, cropH = crop.h * size.h;
  const borderShare = whole ? 0 : state.border / 100;
  const scale = Math.min(1, maxSide / (Math.max(cropW, cropH) * (1 + 2 * borderShare)));

  // Turn the whole photo at the final scale, then cut the crop out of it.
  const turned = canvasOf(size.w * scale, size.h * scale);
  const tctx = turned.getContext('2d');
  tctx.imageSmoothingQuality = 'high';
  tctx.translate(turned.width / 2, turned.height / 2);
  // Mirror in the finished photo's frame, after turning: a flip is always
  // left-to-right as it looks, whichever way the photo was turned.
  if (state.flip) tctx.scale(-1, 1);
  tctx.rotate(state.rotate * Math.PI / 180);
  const drawW = (state.rotate % 180 === 0 ? turned.width : turned.height);
  const drawH = (state.rotate % 180 === 0 ? turned.height : turned.width);
  tctx.drawImage(bitmap, -drawW / 2, -drawH / 2, drawW, drawH);

  let content = canvasOf(cropW * scale, cropH * scale);
  content.getContext('2d').drawImage(
    turned, crop.x * turned.width, crop.y * turned.height, crop.w * turned.width, crop.h * turned.height,
    0, 0, content.width, content.height);
  content = blurCanvas(content, state.blur);
  adjustPixels(content, state);
  if (whole) return content;
  drawWords(content, state);

  const border = Math.round(Math.min(content.width, content.height) * borderShare);
  if (!border) return content;
  const framed = canvasOf(content.width + 2 * border, content.height + 2 * border);
  const fctx = framed.getContext('2d');
  fctx.fillStyle = state.borderColour;
  fctx.fillRect(0, 0, framed.width, framed.height);
  fctx.drawImage(content, border, border);
  return framed;
}

let editor = null;

function initImageEditor() {
  const dialog = document.getElementById('image-editor');
  if (!dialog || editor) return editor;
  const $ = function (id) { return document.getElementById(id); };
  const canvas = $('ie-canvas');
  const box = $('ie-crop');
  const stage = $('ie-stage');
  const ed = { dialog: dialog, bitmap: null, original: null, state: defaultEditState(), onApply: null, cropping: false, frame: 0 };

  function syncControls() {
    const s = ed.state;
    $('ie-aspect').value = s.aspect;
    ['brightness', 'contrast', 'saturation', 'warmth', 'blur'].forEach(function (key) {
      $('ie-' + key).value = s[key];
      $('ie-' + key + '-value').textContent = s[key];
    });
    $('ie-text').value = s.text;
    $('ie-text-pos').value = s.textPos;
    $('ie-text-size').value = s.textSize;
    $('ie-text-font').value = s.font;
    $('ie-text-colour').value = s.colour;
    $('ie-text-outline').checked = s.outline;
    $('ie-text-band').checked = s.band;
    $('ie-border').value = s.border;
    $('ie-border-colour').value = s.borderColour;
  }

  function placeBox() {
    box.hidden = !ed.cropping;
    if (!ed.cropping) return;
    const c = ed.state.crop;
    const r = canvas.getBoundingClientRect();
    const sr = stage.getBoundingClientRect();
    box.style.left = (r.left - sr.left + c.x * r.width) + 'px';
    box.style.top = (r.top - sr.top + c.y * r.height) + 'px';
    box.style.width = (c.w * r.width) + 'px';
    box.style.height = (c.h * r.height) + 'px';
  }

  function draw() {
    cancelAnimationFrame(ed.frame);
    ed.frame = requestAnimationFrame(function () {
      if (!ed.bitmap) return;
      const out = composite(ed.bitmap, ed.state, PREVIEW_MAX_SIDE, ed.cropping);
      canvas.width = out.width;
      canvas.height = out.height;
      canvas.getContext('2d').drawImage(out, 0, 0);
      const size = orientedSize(ed.bitmap, ed.state);
      const c = ed.state.crop;
      const share = 1 + 2 * ed.state.border / 100;
      const long = Math.max(c.w * size.w, c.h * size.h) * share;
      const scale = Math.min(1, OUTPUT_MAX_SIDE / long);
      $('ie-size').textContent = Math.round(c.w * size.w * scale) + ' × ' + Math.round(c.h * size.h * scale) + ' px';
      placeBox();
    });
  }

  function set(key, value) { ed.state[key] = value; draw(); }

  $('ie-aspect').addEventListener('change', function () {
    ed.state.aspect = this.value;
    if (this.value !== 'free') ed.state.crop = fitCrop(ed.bitmap, ed.state);
    draw();
  });
  ['brightness', 'contrast', 'saturation', 'warmth', 'blur'].forEach(function (key) {
    $('ie-' + key).addEventListener('input', function () {
      $('ie-' + key + '-value').textContent = this.value;
      set(key, Number(this.value));
    });
  });
  document.querySelectorAll('[data-ie-rotate]').forEach(function (button) {
    button.addEventListener('click', function () {
      // Mirrored, the photo turns the other way for the same angle.
      const turn = Number(button.dataset.ieRotate) * (ed.state.flip ? -1 : 1);
      ed.state.rotate = (ed.state.rotate + turn + 360) % 360;
      // The old crop was for the photo the other way round.
      ed.state.crop = ed.state.aspect === 'free' ? { x: 0, y: 0, w: 1, h: 1 } : fitCrop(ed.bitmap, ed.state);
      draw();
    });
  });
  $('ie-flip').addEventListener('click', function () {
    const c = ed.state.crop;
    ed.state.flip = !ed.state.flip;
    ed.state.crop = { x: 1 - c.x - c.w, y: c.y, w: c.w, h: c.h };
    draw();
  });
  $('ie-crop-toggle').addEventListener('click', function () {
    ed.cropping = !ed.cropping;
    this.setAttribute('aria-pressed', String(ed.cropping));
    this.textContent = ed.cropping ? 'Done cropping' : 'Adjust crop';
    draw();
  });
  $('ie-text').addEventListener('input', function () { set('text', this.value); });
  $('ie-text-pos').addEventListener('change', function () { set('textPos', this.value); });
  $('ie-text-size').addEventListener('input', function () { set('textSize', Number(this.value)); });
  $('ie-text-font').addEventListener('change', function () {
    ed.state.font = this.value;
    if (this.value === 'serif' && document.fonts) {
      document.fonts.load('bold 40px "' + CARD_FONT + '"').then(draw, draw);
    } else { draw(); }
  });
  $('ie-text-colour').addEventListener('input', function () { set('colour', this.value); });
  $('ie-text-outline').addEventListener('change', function () { set('outline', this.checked); });
  $('ie-text-band').addEventListener('change', function () { set('band', this.checked); });
  $('ie-border').addEventListener('input', function () { set('border', Number(this.value)); });
  $('ie-border-colour').addEventListener('input', function () { set('borderColour', this.value); });

  // Dragging the crop box: inside moves it, a corner resizes it, keeping the
  // chosen shape unless it is Free.
  let drag = null;
  box.addEventListener('pointerdown', function (event) {
    event.preventDefault();
    box.setPointerCapture(event.pointerId);
    const r = canvas.getBoundingClientRect();
    drag = { edge: event.target.dataset.edge || 'move', x: event.clientX, y: event.clientY, start: Object.assign({}, ed.state.crop), w: r.width, h: r.height };
  });
  box.addEventListener('pointermove', function (event) {
    if (!drag) return;
    const dx = (event.clientX - drag.x) / drag.w, dy = (event.clientY - drag.y) / drag.h;
    const s = drag.start;
    let c = Object.assign({}, s);
    const min = 0.05;
    if (drag.edge === 'move') {
      c.x = Math.min(Math.max(0, s.x + dx), 1 - s.w);
      c.y = Math.min(Math.max(0, s.y + dy), 1 - s.h);
    } else {
      const west = drag.edge.indexOf('w') !== -1, north = drag.edge.indexOf('n') !== -1;
      let w = Math.max(min, s.w + (west ? -dx : dx));
      let h = Math.max(min, s.h + (north ? -dy : dy));
      const ratio = Number(ed.state.aspect);
      if (ratio) {
        const size = orientedSize(ed.bitmap, ed.state);
        h = (w * size.w / ratio) / size.h;
      }
      const right = s.x + s.w, bottom = s.y + s.h;
      let x = west ? right - w : s.x;
      let y = north ? bottom - h : s.y;
      // Never past the photo's edge: shrink back to fit, keeping the shape.
      const fitW = west ? right : 1 - s.x;
      const fitH = north ? bottom : 1 - s.y;
      const shrink = Math.min(1, fitW / w, fitH / h);
      w *= shrink; h *= shrink;
      x = west ? right - w : s.x;
      y = north ? bottom - h : s.y;
      c = { x: x, y: y, w: w, h: h };
    }
    ed.state.crop = c;
    placeBox();
  });
  box.addEventListener('pointerup', function () { drag = null; draw(); });
  window.addEventListener('resize', placeBox);

  $('ie-reset').addEventListener('click', function () {
    ed.state = defaultEditState();
    syncControls();
    draw();
  });
  $('ie-cancel').addEventListener('click', function () { dialog.close(); });
  $('ie-apply').addEventListener('click', async function () {
    const button = this;
    button.disabled = true;
    try {
      if (ed.state.font === 'serif' && ed.state.text && document.fonts) {
        await document.fonts.load('bold 40px "' + CARD_FONT + '"');
      }
      const out = composite(ed.bitmap, ed.state, OUTPUT_MAX_SIDE, false);
      const blob = await new Promise(function (resolve) { out.toBlob(resolve, 'image/jpeg', 0.92); });
      const base = (ed.original.name || 'photo').replace(/\.[^.]+$/, '');
      const edited = new File([blob], base + '-edited.jpg', { type: 'image/jpeg' });
      editHistory.set(edited, { original: ed.original, state: JSON.parse(JSON.stringify(ed.state)) });
      const done = ed.onApply;
      dialog.close();
      if (done) done(edited);
    } finally {
      button.disabled = false;
    }
  });
  dialog.addEventListener('close', function () { ed.bitmap = null; ed.onApply = null; });

  ed.open = async function (file, onApply) {
    const past = editHistory.get(file);
    ed.original = past ? past.original : file;
    ed.state = past ? JSON.parse(JSON.stringify(past.state)) : defaultEditState();
    ed.onApply = onApply;
    ed.cropping = false;
    $('ie-crop-toggle').textContent = 'Adjust crop';
    $('ie-crop-toggle').setAttribute('aria-pressed', 'false');
    syncControls();
    try {
      ed.bitmap = await loadBitmap(ed.original);
    } catch (err) {
      alert('This photo could not be opened for editing.');
      return;
    }
    dialog.showModal();
    draw();
  };
  editor = ed;
  return ed;
}

// Open the editor on a photo; onApply gets the edited File.
function openImageEditor(file, onApply) {
  const ed = initImageEditor();
  if (!ed) return false;
  ed.open(file, onApply);
  return true;
}
