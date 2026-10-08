// Which post of a thread each photo goes on.
//
// Every photo gets a "Post n" menu, named photo_post, in the order the photos
// are sent: the photos already on the post (edit page) come first, then the
// new ones in the order the strip shows them. The server reads the menus by
// position, so only photos that are really going (a kept one, a new one) may
// have an enabled menu. The menus are shown, and sent, only while a thread is
// being written; for a single post they are hidden and disabled.
//
// The choice is remembered per File, so it survives the strip being redrawn
// when another photo is added or removed, and follows an edited copy.
function initPhotoPlacement(options) {
  const root = options.editor;            // the thread editor's element, or null
  const isThread = options.isThread || function () { return !!root && !root.closest('[hidden]'); };
  const choices = new WeakMap();          // File -> box number
  const kept = new Map();                 // kept <select> -> its kept checkbox's value (edit page)

  function boxCount() {
    return root ? root.querySelectorAll('.thread-part').length : 0;
  }

  function fill(select, current) {
    const count = Math.max(boxCount(), 2);
    const wanted = Math.min(Number(current) || 1, count);
    select.replaceChildren();
    for (let n = 1; n <= count; n++) {
      const option = document.createElement('option');
      option.value = String(n);
      option.textContent = 'Post ' + n;
      select.append(option);
    }
    select.value = String(wanted);
  }

  function menu(current, label) {
    const select = document.createElement('select');
    select.name = 'photo_post';
    select.className = 'photo-post';
    select.setAttribute('aria-label', label);
    fill(select, current);
    return select;
  }

  function update() {
    const on = isThread();
    const counts = {};
    document.querySelectorAll('select.photo-post').forEach(function (select) {
      const box = select.closest('.kept-image');
      const keeping = !box || !box.querySelector('input[name="keep_images"]') ||
        box.querySelector('input[name="keep_images"]').checked;
      const current = select.value;
      if (select.options.length !== Math.max(boxCount(), 2)) fill(select, current);
      select.hidden = !on;
      select.disabled = !on || !keeping;
      if (on && keeping) counts[select.value] = (counts[select.value] || 0) + 1;
    });
    if (!root) return;
    root.querySelectorAll('.thread-part').forEach(function (box, i) {
      const n = counts[String(i + 1)] || 0;
      box.querySelector('.thread-photos').textContent = n ? n + (n === 1 ? ' photo' : ' photos') : '';
    });
  }

  function decorate(figure, file) {
    const select = menu(choices.get(file), 'Which post gets ' + file.name);
    select.addEventListener('change', function () { choices.set(file, select.value); update(); });
    choices.set(file, select.value);
    figure.append(select);
    update();
  }

  // Photos already on the post (edit page): a menu inside each, preset to the
  // post it is on now.
  document.querySelectorAll('.kept-image[data-post]').forEach(function (box) {
    const select = menu(box.dataset.post, 'Which post gets this photo');
    select.addEventListener('change', update);
    const keep = box.querySelector('input[name="keep_images"]');
    if (keep) keep.addEventListener('change', update);
    box.append(select);
  });

  if (root) root.addEventListener('thread-changed', update);
  update();
  return {
    decorate: decorate,
    onReplace: function (before, after) { choices.set(after, choices.get(before)); },
    update: update,
  };
}
