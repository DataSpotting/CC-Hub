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

function updateCounters(form) {
  const textarea = form.querySelector('[data-post-text]');
  if (!textarea) return;
  const text = textarea.value.trim();
  form.querySelectorAll('[data-counter]').forEach(function (el) {
    const chip = el.closest('.platform-chip');
    const limit = Number(el.dataset.limit);
    const length = (el.dataset.counter === 'bluesky' ? countGraphemes(text) : text.length)
      + Number(el.dataset.linkCost || 0);
    el.textContent = length + '/' + limit;
    el.title = length > limit ? (length - limit) + ' over the limit' : (limit - length) + ' left';
    const ticked = chip.querySelector('input[type=checkbox]').checked;
    chip.classList.toggle('over', ticked && length > limit);
    chip.classList.toggle('warn', ticked && length <= limit && length >= limit * WARN_AT);
  });
}

document.querySelectorAll('form.draft-edit').forEach(function (form) {
  const textarea = form.querySelector('[data-post-text]');
  if (textarea) textarea.addEventListener('input', function () { updateCounters(form); });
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
