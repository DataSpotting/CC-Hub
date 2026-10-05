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

// A line of three dashes starts the next post of a thread (curator/threads.py).
const SPLIT = /^[ \t]*-{3,}[ \t]*$/m;

function postParts(text) {
  const parts = text.split(SPLIT).map(function (p) { return p.trim(); }).filter(Boolean);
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
  if (textarea) textarea.addEventListener('input', function () { updateCounters(form); });
  const kind = form.querySelector('[data-post-kind]');
  if (kind) {
    kind.addEventListener('change', function () { showForKind(form); updateCounters(form); });
    showForKind(form);
  }
  const auto = form.querySelector('[data-thread-auto]');
  if (auto) auto.addEventListener('change', function () { updateCounters(form); });
  form.querySelectorAll('[data-platform-toggle]').forEach(function (box) {
    box.addEventListener('change', function () { updateCounters(form); });
  });
  updateCounters(form);

  const input = form.querySelector('[data-drop-input]');
  if (input) {
    initImageDrop(input, form.querySelector('[data-drop-zone]'),
                  form.querySelector('[data-drop-strip]'), form, Number(input.dataset.max) || 1);
  }
});
