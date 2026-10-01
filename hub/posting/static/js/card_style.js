// The card style controls in templates/_card_style.html: which fields show for
// the chosen layout, the text grid, and the crop sliders. `onChange` is called
// whenever anything that changes the card is touched, for a live preview.
function initCardStyle(root, onChange) {
  if (!root) return function () {};
  const layout = root.querySelector('[name="card_layout"]');
  const cell = root.querySelector('[name="card_text_cell"]');
  const adjust = root.querySelector('[name="card_adjust_crop"]');
  const ownEnd = root.querySelector('[name="card_own_end"]');
  const endInput = root.querySelector('[name="card_end"]');
  const notify = function () { if (onChange) onChange(); };

  function sync() {
    const grid = layout.value === 'overlay' || layout.value === 'whole';
    root.querySelectorAll('[data-style-when="grid"]').forEach(function (el) { el.hidden = !grid; });
    // Disabled inputs are not submitted: an unticked box means "inherit".
    root.querySelectorAll('[data-crop-controls] input').forEach(function (el) { el.disabled = !adjust.checked; });
    root.querySelector('[data-crop-controls]').hidden = !adjust.checked;
    endInput.disabled = !ownEnd.checked;
    root.querySelectorAll('[data-cell]').forEach(function (button) {
      button.classList.toggle('active', button.dataset.cell === cell.value);
    });
    root.querySelectorAll('[data-range-value]').forEach(function (label) {
      const input = root.querySelector('[name="' + label.dataset.rangeValue + '"]');
      label.textContent = input ? '(' + input.value + ')' : '';
    });
  }

  root.addEventListener('click', function (event) {
    const button = event.target.closest('[data-cell]');
    if (!button) return;
    cell.value = button.dataset.cell;
    sync();
    notify();
  });
  root.addEventListener('change', function () { sync(); notify(); });
  root.addEventListener('input', function (event) {
    if (event.target.type === 'range') { sync(); notify(); }
  });
  sync();
  return sync;
}

// "Select all" / "Clear" for a list of platform checkboxes. A change event is
// dispatched on each box that flips, so the page's own handlers (option panels,
// character counters) run exactly as if it had been clicked.
function initSelectAll(container) {
  if (!container) return;
  container.addEventListener('click', function (event) {
    const button = event.target.closest('[data-select-all]');
    if (!button) return;
    const want = button.dataset.selectAll === 'on';
    container.querySelectorAll('input[name="platforms"]').forEach(function (box) {
      if (box.checked !== want) {
        box.checked = want;
        box.dispatchEvent(new Event('change', { bubbles: true }));
      }
    });
  });
}

// Drag a rendered card preview to reposition the photo inside its frame.
// Dragging right moves the photo right, which reveals more of its left side,
// so the crop position (0 = keep the left/top) goes down. The preview is a
// finished card, not the photo, so the true pixel overflow is unknown here;
// DRAG_GAIN stands in for it. Whatever is dragged ends up in the same two
// sliders as before, which stay available for fine adjustment.
const DRAG_GAIN = 1.6;

function initCardDrag(img, styleRoot) {
  if (!img || !styleRoot) return;
  const adjust = styleRoot.querySelector('[name="card_adjust_crop"]');
  const fx = styleRoot.querySelector('[name="card_focus_x"]');
  const fy = styleRoot.querySelector('[name="card_focus_y"]');
  if (!adjust || !fx || !fy) return;

  img.classList.add('drag-focus');
  img.draggable = false;
  img.title = 'Drag to move the photo inside its frame';
  let start = null;

  const clamp = function (v) { return Math.min(100, Math.max(0, v)); };

  img.addEventListener('pointerdown', function (event) {
    if (event.button !== undefined && event.button !== 0) return;
    start = {
      x: event.clientX, y: event.clientY,
      fx: Number(fx.value), fy: Number(fy.value),
      w: img.clientWidth || 1, h: img.clientHeight || 1,
    };
    img.setPointerCapture(event.pointerId);
    img.classList.add('dragging');
    event.preventDefault();
  });

  img.addEventListener('pointermove', function (event) {
    if (!start) return;
    if (!adjust.checked) {
      // Dragging is asking to move the photo; turn the controls on for it.
      adjust.checked = true;
      adjust.dispatchEvent(new Event('change', { bubbles: true }));
    }
    fx.value = Math.round(clamp(start.fx - (event.clientX - start.x) / start.w * 100 * DRAG_GAIN));
    fy.value = Math.round(clamp(start.fy - (event.clientY - start.y) / start.h * 100 * DRAG_GAIN));
    // `input` on a range is what initCardStyle listens to: it refreshes the
    // labels and asks the page for a new preview.
    fx.dispatchEvent(new Event('input', { bubbles: true }));
  });

  function end() {
    start = null;
    img.classList.remove('dragging');
  }
  img.addEventListener('pointerup', end);
  img.addEventListener('pointercancel', end);
}

// Drag a photo inside its frame (an <img> with object-fit: cover) to set its
// crop position. With the box and the photo's natural size known the mapping is
// exact: the photo follows the pointer one to one. `onChange(x, y)` gets the
// new 0-100 position after every move.
function initDragFocus(img, getXY, onChange) {
  img.classList.add('drag-focus');
  img.draggable = false;
  let start = null;

  img.addEventListener('pointerdown', function (event) {
    if (event.button !== undefined && event.button !== 0) return;
    const [x, y] = getXY();
    const box = { w: img.clientWidth, h: img.clientHeight };
    const nat = { w: img.naturalWidth || box.w, h: img.naturalHeight || box.h };
    const scale = Math.max(box.w / nat.w, box.h / nat.h);
    start = {
      px: event.clientX, py: event.clientY, x: x, y: y,
      // How far the photo overhangs its frame on each axis, in screen pixels.
      ox: nat.w * scale - box.w, oy: nat.h * scale - box.h,
    };
    img.setPointerCapture(event.pointerId);
    img.classList.add('dragging');
    event.preventDefault();
  });

  img.addEventListener('pointermove', function (event) {
    if (!start) return;
    const clamp = function (v) { return Math.round(Math.min(100, Math.max(0, v))); };
    // An axis with no overhang has nothing to move.
    const x = start.ox > 0.5 ? clamp(start.x - (event.clientX - start.px) / start.ox * 100) : start.x;
    const y = start.oy > 0.5 ? clamp(start.y - (event.clientY - start.py) / start.oy * 100) : start.y;
    onChange(x, y);
  });

  function end() { start = null; img.classList.remove('dragging'); }
  img.addEventListener('pointerup', end);
  img.addEventListener('pointercancel', end);
}
