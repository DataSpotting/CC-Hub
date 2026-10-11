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
                  form.querySelector('[data-drop-strip]'), form, Number(input.dataset.max) || 1);
  }
});

// "Make a meme / quote card": the posting app's maker opens in a popup and sends the
// finished picture back, which joins this draft's photos like a pasted one. Only the
// popup this page opened, from the posting app's own origin, is listened to.
(function () {
  const config = document.getElementById('maker-config');
  const origin = config ? config.dataset.origin : '';
  if (!origin) return;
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
    pending = null;
  });
})();
