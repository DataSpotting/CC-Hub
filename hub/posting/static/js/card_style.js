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
