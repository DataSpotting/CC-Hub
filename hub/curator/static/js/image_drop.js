// Paste, drop or pick photos into a file input, with thumbnails.
//
// Adapted from the posting app's static/js/image_drop.js (the two share no
// code). The files end up in the ordinary <input type="file">, set through a
// DataTransfer, so the form posts them exactly as if they had been picked --
// the server's checks are the same whichever way a photo arrived. Unlike
// Compose this page has a form per draft, so pasting is listened for on one
// form, not the whole document: a photo goes to the draft it was pasted into.
function initImageDrop(input, zone, strip, scope, maxFiles) {
  if (!input || !zone || !strip || !scope || typeof DataTransfer === 'undefined') return;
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
      img.title = file.name + ' (saved when you press any button below)';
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
      strip.append(figure);
    });
  }

  function add(list) {
    const images = Array.from(list || []).filter(function (file) {
      return file.type && file.type.indexOf('image/') === 0;
    });
    if (!images.length) return false;
    files = files.concat(images).slice(0, maxFiles);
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
  [zone, scope.querySelector('textarea')].forEach(function (target) {
    if (!target) return;
    ['dragenter', 'dragover'].forEach(function (name) {
      target.addEventListener(name, function (event) {
        if (!event.dataTransfer || Array.from(event.dataTransfer.types).indexOf('Files') === -1) return;
        event.preventDefault();
        zone.classList.add('dragging');
      });
    });
    ['dragleave', 'drop'].forEach(function (name) {
      target.addEventListener(name, function () { zone.classList.remove('dragging'); });
    });
    target.addEventListener('drop', function (event) {
      if (!event.dataTransfer || !event.dataTransfer.files.length) return;
      event.preventDefault();
      add(event.dataTransfer.files);
    });
  });

  scope.addEventListener('paste', function (event) {
    const data = event.clipboardData;
    if (!data) return;
    const images = Array.from(data.files || []).filter(function (file) {
      return file.type.indexOf('image/') === 0;
    });
    if (!images.length) return;
    // Something that is also text (a copied web page brings both) is a text
    // paste; leave it alone.
    if (data.types.indexOf('text/plain') !== -1) return;
    event.preventDefault();
    add(images.map(named));
  });
  return { add: add };
}
