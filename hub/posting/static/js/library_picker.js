// Choosing photos from the library. The chosen files are fetched and handed
// to onPick as File objects, which the page adds to its ordinary photo field:
// the server receives a normal upload and the post gets a copy of its own, so
// posting (which deletes a post's photos) never touches the library.
let libraryPicker = null;

function initLibraryPicker() {
  const dialog = document.getElementById('library-picker');
  if (!dialog || libraryPicker) return libraryPicker;
  const $ = function (id) { return document.getElementById(id); };
  const lp = { dialog: dialog, onPick: null, max: 10, page: 0, query: '', chosen: new Map(), timer: 0 };

  function syncButton() {
    const n = lp.chosen.size;
    $('lp-add').disabled = n === 0;
    $('lp-add').textContent = n > 1 ? 'Add ' + n + ' photos' : 'Add';
  }

  async function load(fresh) {
    if (fresh) { lp.page = 0; $('lp-grid').replaceChildren(); }
    $('lp-status').textContent = 'Loading…';
    let data;
    try {
      const response = await fetch('/api/library?q=' + encodeURIComponent(lp.query) + '&page=' + lp.page,
        { headers: { 'Accept': 'application/json' } });
      data = await response.json();
      if (!response.ok) throw new Error(data.error || response.status);
    } catch (err) {
      $('lp-status').textContent = 'The library could not be loaded.';
      return;
    }
    data.photos.forEach(function (photo) { $('lp-grid').append(tile(photo)); });
    $('lp-empty').hidden = !(data.total === 0 && !lp.query);
    $('lp-status').textContent = data.total
      ? data.total + ' photo' + (data.total === 1 ? '' : 's')
      : (lp.query ? 'Nothing matches.' : '');
    $('lp-more').hidden = !data.more;
  }

  // Built with elements: a name is whatever the operator typed.
  function tile(photo) {
    const pick = document.createElement('button');
    pick.type = 'button';
    pick.className = 'lp-tile';
    pick.title = photo.name + ' (' + photo.width + ' × ' + photo.height + ')';
    pick.setAttribute('aria-pressed', String(lp.chosen.has(photo.id)));
    const img = document.createElement('img');
    img.src = photo.url;
    img.alt = photo.name;
    img.loading = 'lazy';
    const label = document.createElement('span');
    label.textContent = photo.name;
    pick.append(img, label);
    pick.addEventListener('click', function () {
      if (lp.max === 1) {
        lp.chosen = new Map([[photo.id, photo]]);
        finish();
        return;
      }
      if (lp.chosen.has(photo.id)) lp.chosen.delete(photo.id);
      else if (lp.chosen.size < lp.max) lp.chosen.set(photo.id, photo);
      pick.setAttribute('aria-pressed', String(lp.chosen.has(photo.id)));
      syncButton();
    });
    return pick;
  }

  async function finish() {
    const photos = Array.from(lp.chosen.values());
    $('lp-add').disabled = true;
    $('lp-status').textContent = 'Adding…';
    const files = [];
    for (const photo of photos) {
      try {
        const response = await fetch(photo.url);
        if (!response.ok) throw new Error(response.status);
        const blob = await response.blob();
        files.push(new File([blob], photo.name + '.jpg', { type: blob.type || 'image/jpeg' }));
        // Moves it to the front of the picker; nothing depends on it arriving.
        fetch('/api/library/' + photo.id + '/used', { method: 'POST', headers: { 'Accept': 'application/json' } })
          .catch(function () {});
      } catch (err) {
        $('lp-status').textContent = '“' + photo.name + '” could not be fetched.';
        syncButton();
        return;
      }
    }
    const done = lp.onPick;
    dialog.close();
    if (done && files.length) done(files);
  }

  $('lp-search').addEventListener('input', function () {
    clearTimeout(lp.timer);
    const value = this.value;
    lp.timer = setTimeout(function () { lp.query = value.trim(); load(true); }, 300);
  });
  $('lp-more').addEventListener('click', function () { lp.page += 1; load(false); });
  $('lp-cancel').addEventListener('click', function () { dialog.close(); });
  $('lp-add').addEventListener('click', finish);

  lp.open = function (onPick, options) {
    lp.onPick = onPick;
    lp.max = Math.max(1, (options && options.max) || 10);
    lp.chosen = new Map();
    $('lp-hint').textContent = lp.max === 1 ? 'Click a photo to use it.' : 'Click photos to choose them, then Add.';
    $('lp-add').hidden = lp.max === 1;
    syncButton();
    load(true);
    dialog.showModal();
  };
  libraryPicker = lp;
  return lp;
}

function openLibraryPicker(onPick, options) {
  const lp = initLibraryPicker();
  if (!lp) return false;
  lp.open(onPick, options);
  return true;
}
