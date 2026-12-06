// The Posts page: live character counts on each draft, and photo pasting.
//
// Each platform chip carries its limit and what the link costs there
// (data-limit, data-link-cost); the server already rendered the counts, so
// this only keeps them current while typing. Text only -- no innerHTML.

// Bluesky counts graphemes, not code points, so a family emoji is 1 not 7.
// Intl.Segmenter matches that; the fallback is the naive count.
const segmenter = (typeof Intl !== 'undefined' && Intl.Segmenter)
  ? new Intl.Segmenter('en', { granularity: 'grapheme' })
  : null;

function countGraphemes(text) {
  if (!segmenter) return [...text].length;
  let n = 0;
  for (const _ of segmenter.segment(text)) n++;
  return n;
}

// Yellow from here, red past the limit -- only on platforms that are ticked.
const WARN_AT = 0.85;

// A line of three dashes starts the next post of a thread (curator/threads.py),
// or the em dash autocorrect makes of them.
const SPLIT = /^[ \t]*(?:-{3,}|[\u2013\u2014]+)[ \t]*$/m;

// Lines at the top of a post that set something for it alone (@photo 2,
// @tags #a #b, @topic Economy) are not words that get sent.
const DIRECTIVE = /^[ \t]*@(photos?|tags?|hashtags?|topic)\b/i;

function withoutDirectives(part) {
  const lines = part.split('\n');
  while (lines.length && (!lines[0].trim() || DIRECTIVE.test(lines[0]))) lines.shift();
  return lines.join('\n').trim();
}

function postParts(text) {
  const parts = text.split(SPLIT).map(withoutDirectives).filter(Boolean);
  return parts.length >= 2 ? parts : [];
}

function kindOf(form) {
  const select = form.querySelector('[data-post-kind]');
  return select ? select.value : 'article';
}

function updateCounters(form) {
  const textarea = form.querySelector('[data-post-text]');
  if (!textarea) return;
  const parts = postParts(textarea.value);
  const text = parts.length ? parts.join('\n\n') : textarea.value.trim();
  const auto = form.querySelector('[data-thread-auto]');
  const threaded = parts.length > 0 || (auto && auto.checked);
  // Only an article post sends its link, so only it costs characters.
  const sendsLink = kindOf(form) === 'article';
  form.querySelectorAll('[data-counter]').forEach(function (el) {
    const chip = el.closest('.platform-chip');
    const limit = Number(el.dataset.limit);
    const count = el.dataset.counter === 'bluesky' ? countGraphemes : function (t) { return t.length; };
    const longest = parts.length ? Math.max.apply(null, parts.map(count)) : count(text);
    const length = longest + (sendsLink ? Number(el.dataset.linkCost || 0) : 0);
    // Where the platform threads, a long post becomes a thread rather than a refusal.
    const splits = threaded && el.dataset.threads === '1';
    el.textContent = length + '/' + limit + (splits && length > limit ? ' · thread' : '');
    el.title = length > limit
      ? (splits ? 'Goes out as a thread here' : (length - limit) + ' over the limit')
      : (limit - length) + ' left';
    const ticked = chip.querySelector('input[type=checkbox]').checked;
    chip.classList.toggle('over', ticked && length > limit && !splits);
    chip.classList.toggle('warn', ticked && !splits && length <= limit && length >= limit * WARN_AT);
  });
}

// The thread as it will be cut: one line per post, with where a post is
// still too long for a ticked platform (the droplet splits that one again).
function updateThreadPreview(form) {
  const box = form.querySelector('[data-thread-preview]');
  const textarea = form.querySelector('[data-post-text]');
  if (!box || !textarea) return;
  const parts = postParts(textarea.value);
  const auto = form.querySelector('[data-thread-auto]');
  box.replaceChildren();
  if (!parts.length) {
    box.hidden = !(auto && auto.checked);
    if (!box.hidden) {
      box.append(el('p', 'small', 'Splits into a thread only where it is too long. Press Check to see exactly how, ' +
                                   'or put a line of --- where you want each post to start.'));
    }
    return;
  }
  box.hidden = false;
  const limits = [];
  form.querySelectorAll('[data-counter]').forEach(function (counter) {
    const chip = counter.closest('.platform-chip');
    if (counter.dataset.threads === '1' && chip.querySelector('input[type=checkbox]').checked) {
      limits.push({ name: chip.querySelector('.chip-name').textContent, limit: Number(counter.dataset.limit),
                    graphemes: counter.dataset.counter === 'bluesky' });
    }
  });
  const head = el('p', 'small');
  head.append(el('strong', null, 'A thread of ' + parts.length + ' posts'),
              document.createTextNode(' on Bluesky, Mastodon and Threads; one post on Facebook and Instagram.'));
  const list = el('ol');
  parts.forEach(function (part) {
    const item = el('li');
    item.append(el('span', 'part-text', part), document.createTextNode(' '),
                el('span', 'muted small', part.length + ' characters'));
    const over = limits.filter(function (l) { return (l.graphemes ? countGraphemes(part) : part.length) > l.limit; });
    if (over.length) {
      item.append(document.createTextNode(' '), el('span', 'warn-text small',
        'too long for ' + over.map(function (l) { return l.name + ' (' + l.limit + ')'; }).join(', ') +
        ': split again there'));
    }
    list.append(item);
  });
  box.append(head, list);
}

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function showForKind(form) {
  const kind = kindOf(form);
  form.querySelectorAll('[data-when-kind]').forEach(function (el) {
    el.hidden = el.dataset.whenKind.split(' ').indexOf(kind) === -1;
  });
  form.querySelectorAll('.chip-note').forEach(function (el) {
    if (el.textContent.indexOf('link ') === 0) el.hidden = kind !== 'article';
  });
}

document.querySelectorAll('form.draft-edit').forEach(function (form) {
  const textarea = form.querySelector('[data-post-text]');
  if (textarea) {
    textarea.addEventListener('input', function () { updateCounters(form); updateThreadPreview(form); });
  }
  const kind = form.querySelector('[data-post-kind]');
  if (kind) {
    kind.addEventListener('change', function () { showForKind(form); updateCounters(form); });
    showForKind(form);
  }
  const auto = form.querySelector('[data-thread-auto]');
  if (auto) auto.addEventListener('change', function () { updateCounters(form); updateThreadPreview(form); });
  updateThreadPreview(form);
  form.querySelectorAll('[data-platform-toggle]').forEach(function (box) {
    box.addEventListener('change', function () { updateCounters(form); updateThreadPreview(form); });
  });
  updateCounters(form);

  const input = form.querySelector('[data-drop-input]');
  if (input) {
    form.imageDrop = initImageDrop(input, form.querySelector('[data-drop-zone]'),
                  form.querySelector('[data-drop-strip]'), {
                    scope: form, maxFiles: Number(input.dataset.max) || 1,
                    titleNote: ' (saved when you press any button below)' });
  }
});

// "Make a meme / quote card": posting's maker opens in a popup and sends the finished
// picture back, which joins this draft's photos like a pasted one. Posting is this same
// site, so only the popup this page opened, from this page's own origin, is listened to.
(function () {
  const origin = window.location.origin;
  let pending = null;

  document.addEventListener('click', function (event) {
    const button = event.target.closest('[data-maker]');
    if (!button) return;
    const form = button.closest('form');
    if (!form || !form.imageDrop) return;
    const popup = window.open(button.dataset.maker, 'curator-maker', 'popup,width=1100,height=800');
    if (popup) pending = { popup: popup, form: form };
  });

  window.addEventListener('message', function (event) {
    if (event.origin !== origin || !pending || event.source !== pending.popup) return;
    const data = event.data || {};
    if (data.type !== 'curator-image' || !Array.isArray(data.files)) return;
    const images = data.files.filter(function (file) {
      return file instanceof File && file.type.indexOf('image/') === 0;
    });
    if (images.length) pending.form.imageDrop.add(images);
    // The popup stays open when the operator chose "Add, then make another", so
    // it keeps being listened to until it is closed.
    if (pending.popup.closed) pending = null;
  });
})();


// "Try other models": each ticked model writes the draft in turn (one GPU, so one at
// a time) and its version appears as it finishes. Nothing is saved: "Use this one"
// only fills the post box, and the operator still presses Save. Model output is
// untrusted text, so every piece goes in with textContent.
document.querySelectorAll('details.model-trial').forEach(function (box) {
  const form = box.closest('form');
  const list = box.querySelector('[data-trial-models]');
  const results = box.querySelector('[data-trial-results]');
  const run = box.querySelector('[data-trial-run]');
  const stop = box.querySelector('[data-trial-stop]');
  let loaded = false;
  let controller = null;

  function loadModels() {
    if (loaded) return;
    loaded = true;
    fetch((document.body.dataset.root || '') + '/api/ollama-models').then(function (r) { return r.json(); }).then(function (data) {
      list.textContent = '';
      if (data.error) { list.appendChild(el('span', 'error-text', data.error)); loaded = false; return; }
      if (!data.models.length) { list.appendChild(el('span', 'muted', 'Ollama has no models installed.')); return; }
      data.models.forEach(function (m) {
        const label = el('label', 'check');
        const input = document.createElement('input');
        input.type = 'checkbox';
        input.value = m.name;
        input.checked = m.name === data.default;
        label.appendChild(input);
        label.appendChild(document.createTextNode(' ' + m.name + ' '));
        label.appendChild(el('span', 'muted', '(' + m.size_gb + ' GB)'));
        list.appendChild(label);
      });
    }).catch(function () { loaded = false; list.textContent = 'Could not load the model list.'; });
  }
  box.addEventListener('toggle', function () { if (box.open) loadModels(); });

  function resultCard(model) {
    const card = el('div', 'trial-card');
    card.appendChild(el('strong', '', model));
    const status = el('span', 'muted', ' writing…');
    card.appendChild(status);
    const body = el('div', 'trial-body');
    card.appendChild(body);
    results.appendChild(card);
    return { card: card, status: status, body: body };
  }

  async function runOne(model, signal) {
    const ui = resultCard(model);
    const started = performance.now();
    const ticker = setInterval(function () {
      ui.status.textContent = ' writing… ' + Math.round((performance.now() - started) / 1000) + 's';
    }, 1000);
    try {
      // A summary is tried in the tone picked on the draft, saved or not.
      const toneBox = box.closest('form') && box.closest('form').querySelector('select[name="tone"]');
      const params = new URLSearchParams({ model: model });
      if (toneBox) params.set('tone', toneBox.value);
      const response = await fetch(box.dataset.trialUrl, {
        method: 'POST', body: params, signal: signal,
        headers: { 'Accept': 'application/json' },
      });
      const data = await response.json().catch(function () { return { error: 'Unexpected answer.' }; });
      if (data.error) { ui.status.textContent = ''; ui.body.appendChild(el('p', 'error-text', data.error)); return; }
      ui.status.textContent = ' ' + data.seconds + 's · ' + data.length + ' of ' + data.budget + ' characters';
      if (data.headline) ui.body.appendChild(el('p', 'muted small', 'Headline: ' + data.headline));
      ui.body.appendChild(el('p', 'trial-text', data.text));
      (data.problems || []).forEach(function (p) { ui.body.appendChild(el('p', 'error-text small', p)); });
      const use = el('button', 'btn btn-ghost btn-sm', 'Use this one');
      use.type = 'button';
      use.addEventListener('click', function () {
        const area = form.querySelector('[data-post-text]');
        area.value = data.text;
        area.dispatchEvent(new Event('input', { bubbles: true }));
        ui.status.textContent += ' · in the box above, not saved yet: press Save';
      });
      ui.body.appendChild(use);
    } catch (err) {
      ui.status.textContent = '';
      if (err.name !== 'AbortError') ui.body.appendChild(el('p', 'error-text', 'Request failed: ' + err.message));
      else ui.body.appendChild(el('p', 'muted', 'Stopped.'));
    } finally {
      clearInterval(ticker);
    }
  }

  run.addEventListener('click', async function () {
    const models = Array.from(list.querySelectorAll('input:checked')).map(function (i) { return i.value; });
    if (!models.length) return;
    results.textContent = '';
    controller = new AbortController();
    run.disabled = true;
    stop.hidden = false;
    for (const model of models) {
      if (controller.signal.aborted) break;
      await runOne(model, controller.signal);
    }
    run.disabled = false;
    stop.hidden = true;
  });
  stop.addEventListener('click', function () { if (controller) controller.abort(); });
});
