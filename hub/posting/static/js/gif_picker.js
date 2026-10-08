// Finding a GIF on GIPHY. The chosen one is fetched through the app (which
// only fetches from GIPHY's own hosts) and handed to onPick as a File, which
// the page adds to its ordinary photo field: the server gets a normal upload.
let gifPicker = null;

function initGifPicker() {
  const dialog = document.getElementById('gif-picker');
  if (!dialog || gifPicker) return gifPicker;
  const $ = function (id) { return document.getElementById(id); };
  const gp = { dialog: dialog, onPick: null, query: '', next: 0, timer: 0, token: 0 };

  async function load(fresh) {
    if (fresh) { gp.next = 0; $('gp-grid').replaceChildren(); }
    // A slow answer for an earlier search must not land in a newer one's grid.
    const mine = ++gp.token;
    $('gp-status').textContent = 'Loading…';
    $('gp-more').hidden = true;
    let data;
    try {
      const response = await fetch('/api/gifs/search?q=' + encodeURIComponent(gp.query) + '&offset=' + gp.next,
        { headers: { 'Accept': 'application/json' } });
      data = await response.json().catch(function () { return {}; });
      if (mine !== gp.token) return;
      if (!response.ok) { $('gp-status').textContent = data.error || 'The search failed.'; return; }
    } catch (err) {
      if (mine === gp.token) $('gp-status').textContent = 'The search could not be reached.';
      return;
    }
    data.gifs.forEach(function (gif) { $('gp-grid').append(tile(gif)); });
    $('gp-status').textContent = data.gifs.length || gp.next ? '' : 'Nothing matches.';
    gp.next = data.next;
    $('gp-more').hidden = data.next === null || data.next === undefined;
  }

  // Built with elements: a title is whatever GIPHY's users typed.
  function tile(gif) {
    const pick = document.createElement('button');
    pick.type = 'button';
    pick.className = 'lp-tile';
    pick.title = gif.title || 'GIF';
    const img = document.createElement('img');
    img.src = gif.preview;
    img.alt = gif.title || 'GIF';
    img.loading = 'lazy';
    img.referrerPolicy = 'no-referrer';
    pick.append(img);
    pick.addEventListener('click', function () { choose(gif); });
    return pick;
  }

  async function choose(gif) {
    $('gp-status').textContent = 'Adding…';
    let file;
    try {
      const response = await fetch(gif.file);
      if (!response.ok) {
        const data = await response.json().catch(function () { return {}; });
        $('gp-status').textContent = data.error || 'That GIF could not be fetched.';
        return;
      }
      const blob = await response.blob();
      const name = (gif.title || 'giphy-' + gif.id).replace(/[^\w -]+/g, '').trim().slice(0, 40) || 'giphy';
      file = new File([blob], name + '.gif', { type: 'image/gif' });
    } catch (err) {
      $('gp-status').textContent = 'That GIF could not be fetched.';
      return;
    }
    const done = gp.onPick;
    dialog.close();
    if (done) done([file]);
  }

  $('gp-search').addEventListener('input', function () {
    clearTimeout(gp.timer);
    const value = this.value;
    gp.timer = setTimeout(function () { gp.query = value.trim(); load(true); }, 350);
  });
  $('gp-more').addEventListener('click', function () { load(false); });
  $('gp-cancel').addEventListener('click', function () { dialog.close(); });

  gp.open = function (onPick) {
    gp.onPick = onPick;
    load(true);
    dialog.showModal();
    $('gp-search').focus();
  };
  gifPicker = gp;
  return gp;
}

function openGifPicker(onPick) {
  const gp = initGifPicker();
  if (!gp) return false;
  gp.open(onPick);
  return true;
}
