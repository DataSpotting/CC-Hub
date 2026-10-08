// Paste, drop or pick photos into a file input, with thumbnails.
//
// The files end up in the ordinary <input type="file">, set through a
// DataTransfer, so the form posts them exactly as if they had been picked --
// the server's upload checks are the same whichever way a photo arrived.
function initImageDrop(input, zone, strip, options) {
  if (!input || !zone || !strip || typeof DataTransfer === 'undefined') return;
  options = options || {};
  const maxFiles = options.maxFiles || function () { return 10; };
  let files = [];
  let pasted = 0;

  function sync() {
    const transfer = new DataTransfer();
    files.forEach(function (file) { transfer.items.add(file); });
    input.files = transfer.files;

    // Built with elements rather than innerHTML: a file name is whatever the
    // operator's computer called it.
    strip.replaceChildren();
    files.forEach(function (file, index) {
      const figure = document.createElement('figure');
      const img = document.createElement('img');
      img.alt = file.name;
      img.title = file.name;
      img.src = URL.createObjectURL(file);
      img.addEventListener('load', function () { URL.revokeObjectURL(img.src); });
      const remove = document.createElement('button');
      remove.type = 'button';
      remove.textContent = '×';
      remove.setAttribute('aria-label', 'Remove ' + file.name);
      remove.addEventListener('click', function () {
        files.splice(index, 1);
        sync();
      });
      figure.append(img, remove);
      // An animated GIF is sent as it is; the editor would flatten it to one frame.
      if (options.editable && typeof openImageEditor === 'function' && file.type !== 'image/gif') {
        const edit = document.createElement('button');
        edit.type = 'button';
        edit.className = 'thumb-edit';
        edit.textContent = 'Edit';
        edit.setAttribute('aria-label', 'Edit ' + file.name);
        edit.addEventListener('click', function () {
          openImageEditor(files[index], function (edited) {
            if (options.onReplace) options.onReplace(files[index], edited);
            files[index] = edited;
            sync();
          });
        });
        figure.append(edit);
      }
      if (options.decorate) options.decorate(figure, file, index);
      strip.append(figure);
    });
    if (options.onChange) options.onChange();
  }

  function add(list) {
    const images = Array.from(list || []).filter(function (file) {
      return file.type && file.type.indexOf('image/') === 0;
    });
    if (!images.length) return false;
    const limit = maxFiles();
    files = limit === 1 ? [images[0]] : files.concat(images).slice(0, limit);
    sync();
    return true;
  }

  // A clipboard image is usually called "image.png" whatever it is, so give
  // each one a name of its own.
  function named(file) {
    pasted += 1;
    const extension = (file.type.split('/')[1] || 'png').replace('jpeg', 'jpg');
    return new File([file], 'pasted-' + pasted + '.' + extension, { type: file.type });
  }

  input.addEventListener('change', function () {
    const picked = Array.from(input.files);
    if (!add(picked)) sync();
  });

  zone.addEventListener('click', function () { input.click(); });
  zone.addEventListener('keydown', function (event) {
    if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); input.click(); }
  });
  ['dragenter', 'dragover'].forEach(function (name) {
    zone.addEventListener(name, function (event) {
      event.preventDefault();
      zone.classList.add('dragging');
    });
  });
  ['dragleave', 'drop'].forEach(function (name) {
    zone.addEventListener(name, function () { zone.classList.remove('dragging'); });
  });
  zone.addEventListener('drop', function (event) {
    event.preventDefault();
    add(event.dataTransfer.files);
  });

  document.addEventListener('paste', function (event) {
    // Only while the photo field is on screen.
    if (zone.offsetParent === null) return;
    const data = event.clipboardData;
    if (!data) return;
    const images = Array.from(data.files || []).filter(function (file) {
      return file.type.indexOf('image/') === 0;
    });
    if (!images.length) return;
    // Pasting into a text box something that is also text (a copied web page
    // brings both) is a text paste; leave it alone.
    const target = event.target;
    const typing = target && (target.tagName === 'TEXTAREA' ||
      (target.tagName === 'INPUT' && target.type === 'text'));
    if (typing && data.types.indexOf('text/plain') !== -1) return;
    event.preventDefault();
    add(images.map(named));
  });

  return { add: add, count: function () { return files.length; } };
}
