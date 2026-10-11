// The quote card maker: a quote on a photo of your own, drawn by the server --
// the same render a card post always used, so the preview is the card -- and
// added to the post as an ordinary photo, like a meme. Needs card_style.js
// (initCardStyle, initCardDrag).
let quoteCard = null;

function initQuoteCard() {
  const dialog = document.getElementById('quote-card');
  if (!dialog || quoteCard) return quoteCard;
  const $ = function (id) { return document.getElementById(id); };
  const form = $('qc-form');
  const qc = { dialog: dialog, onAdd: null, firstPhoto: null, url: null, fits: false, timer: 0, abort: null };

  function say(text) { $('qc-status').textContent = text || ''; }
  function fail(text) {
    $('qc-error').textContent = text || '';
    $('qc-error').hidden = !text;
  }

  function sync() {
    $('qc-palette-field').hidden = !$('qc-duotone').checked;
    $('qc-count').textContent = $('qc-text').value.length;
    $('qc-add').disabled = !(qc.url && qc.fits);
  }

  async function render() {
    sync();
    fail('');
    const file = $('qc-photo').files[0];
    if (!file && !$('qc-token').value) { say('Choose a photo to see the card.'); return; }
    if (!$('qc-text').value.trim()) { say('Type a quote to see the card.'); return; }
    // The whole dialog form; the photo goes up once, after that the token stands in.
    const body = new FormData(form);
    if ($('qc-token').value) body.delete('images');
    if (qc.abort) qc.abort.abort();
    qc.abort = new AbortController();
    say('Rendering…');
    try {
      const response = await fetch('/api/compose/card-preview', {
        method: 'POST', body: body, signal: qc.abort.signal, headers: { 'Accept': 'application/json' },
      });
      if (response.status === 401) { fail('Session expired. Reload the page and log in again.'); return; }
      const data = await response.json().catch(function () { return {}; });
      if (data.token) $('qc-token').value = data.token;
      if (!response.ok || data.error) { qc.url = null; qc.fits = false; sync(); say(''); fail(data.error || 'Could not draw the card.'); return; }
      qc.url = data.url;
      qc.fits = data.fits !== false;
      $('qc-img').src = data.url;
      $('qc-img').hidden = false;
      $('qc-empty').hidden = true;
      say(qc.fits ? '' : '');
      fail(qc.fits ? '' : (data.warning || 'The quote is too long to fit.'));
      sync();
    } catch (err) {
      if (err.name !== 'AbortError') fail('Request failed: ' + err.message);
    }
  }

  function later() { sync(); clearTimeout(qc.timer); qc.timer = setTimeout(render, 500); }

  // A new photo means the old scratch copy no longer applies.
  $('qc-photo').addEventListener('change', function () { $('qc-token').value = ''; qc.url = null; later(); });
  form.addEventListener('input', function (event) { if (event.target.id !== 'qc-photo') later(); });
  form.addEventListener('change', function (event) { if (event.target.id !== 'qc-photo') later(); });
  initCardStyle($('qc-style'), later);
  initCardDrag($('qc-img'), $('qc-style'));

  $('qc-use-first').addEventListener('click', function () {
    const file = qc.firstPhoto && qc.firstPhoto();
    if (!file) return;
    const transfer = new DataTransfer();
    transfer.items.add(file);
    $('qc-photo').files = transfer.files;
    $('qc-token').value = '';
    qc.url = null;
    later();
  });

  $('qc-add').addEventListener('click', async function () {
    if (!qc.url || !qc.fits) return;
    $('qc-add').disabled = true;
    say('Adding…');
    try {
      const response = await fetch(qc.url);
      if (!response.ok) throw new Error(response.status);
      const blob = await response.blob();
      const file = new File([blob], 'quote-card.jpg', { type: blob.type || 'image/jpeg' });
      const done = qc.onAdd;
      dialog.close();
      if (done) done([file]);
    } catch (err) {
      say('');
      fail('The card could not be fetched. Try again.');
      sync();
    }
  });
  $('qc-cancel').addEventListener('click', function () { dialog.close(); });

  qc.open = function (onAdd, options) {
    qc.onAdd = onAdd;
    qc.firstPhoto = (options && options.firstPhoto) || null;
    $('qc-use-first').hidden = !(qc.firstPhoto && qc.firstPhoto());
    // Words handed over by the curator: filled in only where nothing is typed yet.
    if (options && options.text && !$('qc-text').value.trim()) {
      $('qc-text').value = options.text;
      if (options.attribution && $('qc-attribution') && !$('qc-attribution').value.trim()) {
        $('qc-attribution').value = options.attribution;
      }
    }
    say('');
    fail('');
    sync();
    dialog.showModal();
  };
  quoteCard = qc;
  return qc;
}

function openQuoteCard(onAdd, options) {
  const qc = initQuoteCard();
  if (!qc) return false;
  qc.open(onAdd, options);
  return true;
}
