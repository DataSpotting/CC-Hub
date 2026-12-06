// Paste, drop or pick photos into a file input, with thumbnails.
//
// The files end up in the ordinary <input type="file">, set through a
// DataTransfer, so the form posts them exactly as if they had been picked --
// the server's upload checks are the same whichever way a photo arrived.
// Every photo goes in as a JPEG, whatever it was. A pasted photo arrives as the
// PNG the clipboard made of it, and a picture saved from a web page is often
// WebP or AVIF under a .jpg name -- the browser then labels it by the name, so
// the server stored the wrong kind. Real JPEGs are kept byte for byte
// (re-encoding only loses quality) and GIFs as they are (one may be animated);
// anything else the browser can draw is redrawn as a JPEG, transparency on
// white. One it cannot draw (HEIC outside Safari) goes up as it is, and the
// server says whether it takes it. The one copy in the hub: the curator's draft
// page loads it too, each draft's form as its ``scope``.
//
// options: maxFiles (a number, or a function giving one), editable, decorate,
// onReplace, onChange, titleNote (added to each thumbnail's title), and scope --
// a form of its own (the curator has one per draft): pasting and dropping on its
// text box then go to that form's photos, not the page's.
const PHOTO_JPEG_QUALITY = 0.92;
// A long side past this is shrunk: the send copies stop at 2048 anyway, and
// a full-size phone photo as a JPEG can pass the upload limit.
const PHOTO_MAX_SIDE = 4096;
const PHOTO_EXTENSIONS = /\.(heic|heif|avif|jxl|bmp|tiff?)$/i;

function isPhotoFile(file) {
  if (!file) return false;
  if (file.type) return file.type.indexOf('image/') === 0;
  // Windows gives no type for a format it does not know, HEIC among them.
  return PHOTO_EXTENSIONS.test(file.name || '');
}

function decodePhoto(file) {
  function viaImage() {
    return new Promise(function (resolve, reject) {
      const url = URL.createObjectURL(file);
      const img = new Image();
      img.onload = function () { URL.revokeObjectURL(url); resolve(img); };
      img.onerror = function () { URL.revokeObjectURL(url); reject(new Error('cannot draw ' + file.name)); };
      img.src = url;
    });
  }
  if (typeof createImageBitmap !== 'function') return viaImage();
  return createImageBitmap(file).catch(viaImage);
}

async function photoAsJpeg(file) {
  const base = (file.name || 'photo').replace(/\.[^.]*$/, '') || 'photo';
  const relabel = function (type, extension) {
    return new File([file], base + extension, { type: type, lastModified: file.lastModified });
  };
  let head;
  try {
    head = new Uint8Array(await file.slice(0, 4).arrayBuffer());
  } catch (error) {
    return file;
  }
  if (head[0] === 0xFF && head[1] === 0xD8 && head[2] === 0xFF) {
    return file.type === 'image/jpeg' && /\.jpe?g$/i.test(file.name || '') ? file : relabel('image/jpeg', '.jpg');
  }
  if (head[0] === 0x47 && head[1] === 0x49 && head[2] === 0x46 && head[3] === 0x38) {
    return file.type === 'image/gif' ? file : relabel('image/gif', '.gif');
  }
  try {
    const picture = await decodePhoto(file);
    const width = picture.naturalWidth || picture.width;
    const height = picture.naturalHeight || picture.height;
    if (!width || !height) return file;
    const scale = Math.min(1, PHOTO_MAX_SIDE / Math.max(width, height));
    const canvas = document.createElement('canvas');
    canvas.width = Math.max(1, Math.round(width * scale));
    canvas.height = Math.max(1, Math.round(height * scale));
    const context = canvas.getContext('2d');
    context.fillStyle = '#fff';
    context.fillRect(0, 0, canvas.width, canvas.height);
    context.drawImage(picture, 0, 0, canvas.width, canvas.height);
    if (picture.close) picture.close();
    const blob = await new Promise(function (resolve) {
      canvas.toBlob(resolve, 'image/jpeg', PHOTO_JPEG_QUALITY);
    });
    if (!blob) return file;
    return new File([blob], base + '.jpg', { type: 'image/jpeg', lastModified: file.lastModified });
  } catch (error) {
    return file;
  }
}

function initImageDrop(input, zone, strip, options) {
  if (!input || !zone || !strip || typeof DataTransfer === 'undefined') return;
  options = options || {};
  const limitOption = options.maxFiles || 10;
  const maxFiles = typeof limitOption === 'function' ? limitOption : function () { return limitOption; };
  const scope = options.scope || null;
  let files = [];
  let pasted = 0;
  // Photos still being turned into JPEGs, counted so the photo limit and
  // count() see them, and the chain that keeps them in the order added.
  let converting = 0;
  let queue = Promise.resolve();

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
      img.title = file.name + (options.titleNote || '');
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
    const images = Array.from(list || []).filter(isPhotoFile);
    if (!images.length) return false;
    converting += images.length;
    const ready = Promise.all(images.map(photoAsJpeg));
    queue = queue.then(function () { return ready; }).then(function (converted) {
      converting -= images.length;
      const limit = maxFiles();
      files = limit === 1 ? [converted[0]] : files.concat(converted).slice(0, limit);
      sync();
    });
    return true;
  }

  // A form sent while a photo is still being converted would carry the
  // original, or nothing: wait for it, then send with the same button.
  if (input.form) {
    input.form.addEventListener('submit', function (event) {
      if (!converting) return;
      event.preventDefault();
      const form = input.form;
      const button = event.submitter && event.submitter.form === form ? event.submitter : undefined;
      queue.then(function () { form.requestSubmit(button); });
    });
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
  // A form of its own: a photo dropped on its text box is that form's too. Only
  // files: text dropped into the box stays the box's.
  const box = scope ? scope.querySelector('textarea') : null;
  if (box) {
    ['dragenter', 'dragover'].forEach(function (name) {
      box.addEventListener(name, function (event) {
        if (!event.dataTransfer || Array.from(event.dataTransfer.types).indexOf('Files') === -1) return;
        event.preventDefault();
        zone.classList.add('dragging');
      });
    });
    ['dragleave', 'drop'].forEach(function (name) {
      box.addEventListener(name, function () { zone.classList.remove('dragging'); });
    });
    box.addEventListener('drop', function (event) {
      if (!event.dataTransfer || !event.dataTransfer.files.length) return;
      event.preventDefault();
      add(event.dataTransfer.files);
    });
  }

  // With a scope, a photo pasted anywhere in that form is its own; otherwise one
  // pasted anywhere on the page, while the photo field is on screen.
  (scope || document).addEventListener('paste', function (event) {
    if (!scope && zone.offsetParent === null) return;
    const data = event.clipboardData;
    if (!data) return;
    const images = Array.from(data.files || []).filter(isPhotoFile);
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

  return { add: add, count: function () { return files.length + converting; } };
}
