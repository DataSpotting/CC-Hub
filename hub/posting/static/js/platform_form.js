// The platform chips and their per-platform boxes, shared by Compose and the
// edit page: live "n/limit" counters and showing only the ticked platforms'
// fields.

// Bluesky counts graphemes, not code points, so a family emoji is 1 not 7.
// Intl.Segmenter matches that; the fallback is the naive count.
const graphemeSegmenter = (typeof Intl !== 'undefined' && Intl.Segmenter)
  ? new Intl.Segmenter('en', { granularity: 'grapheme' })
  : null;

function countGraphemes(text) {
  if (!graphemeSegmenter) return [...text].length;
  let n = 0;
  for (const _ of graphemeSegmenter.segment(text)) n++;
  return n;
}

function selectedPlatforms() {
  return Array.from(document.querySelectorAll('input[name="platforms"]:checked'))
              .map(function (el) { return el.value; });
}

// Each chip shows "n/limit" for the message being typed: yellow from 85% of
// the limit, red once over it. Only ticked platforms are coloured -- a red chip
// for somewhere the post is not going would be noise. When isTyped() is false
// (a quote from the rotation) the chips show just the limit.
//
// A platform's extra fields show only while it is ticked. Inputs in a hidden
// box are disabled so a half-typed subreddit is not submitted for a platform
// that is not selected; a required one is required only while ticked.
// "---" alone on a line ends a post of a thread, and a line like "@photo 2" at the
// top of a post is a setting, not words (the server reads the same marks). A
// counter should show the longest post, not the whole text.
function threadParts(text) {
  const parts = String(text).replace(/\r\n?/g, '\n').split(/^[ \t]*(?:-{3,}|[\u2013\u2014]+)[ \t]*$/m)
    .map(function (raw) {
      const lines = raw.replace(/^\n+|\n+$/g, '').split('\n');
      while (lines.length && (!lines[0].trim() || /^[ \t]*@(photos?|tags?|hashtags?|topic)\b/i.test(lines[0]))) lines.shift();
      return lines.join('\n').trim();
    })
    .filter(Boolean);
  return parts.length >= 2 ? parts : null;
}

function initPlatformForm(options) {
  const textarea = options.textarea;
  const isTyped = options.isTyped || function () { return true; };
  const WARN_AT = 0.85;

  function updateCounters() {
    const parts = textarea && isTyped() ? threadParts(textarea.value) : null;
    const length = textarea && isTyped()
      ? (parts ? Math.max.apply(null, parts.map(countGraphemes)) : countGraphemes(textarea.value)) : null;
    const chosen = selectedPlatforms();
    document.querySelectorAll('[data-counter]').forEach(function (el) {
      const key = el.dataset.counter;
      const limit = Number(el.dataset.limit);
      const chip = el.closest('.platform-chip');
      el.textContent = length === null ? String(limit) : length + '/' + limit;
      el.title = length === null ? 'Character limit'
        : (length > limit ? (length - limit) + ' over the limit' : (limit - length) + ' left');
      const ticked = chosen.includes(key);
      chip.classList.toggle('over', ticked && length !== null && length > limit);
      chip.classList.toggle('warn', ticked && length !== null && length <= limit && length >= limit * WARN_AT);
    });
  }

  function syncPlatformDetails() {
    const chosen = selectedPlatforms();
    let any = false;
    document.querySelectorAll('[data-detail-platform]').forEach(function (box) {
      const on = chosen.includes(box.dataset.detailPlatform);
      box.hidden = !on;
      any = any || on;
      box.querySelectorAll('input, select, textarea').forEach(function (input) {
        input.disabled = !on;
        if (input.hasAttribute('data-required')) input.required = on;
      });
    });
    const details = document.getElementById('platform-details');
    if (details) details.hidden = !any;
  }

  document.querySelectorAll('[data-platform-toggle]').forEach(function (box) {
    box.addEventListener('change', function () {
      syncPlatformDetails();
      updateCounters();
    });
  });
  if (textarea) ['input', 'change'].forEach(function (name) {
    textarea.addEventListener(name, updateCounters);
  });
  const list = document.getElementById('platform-list');
  if (list && typeof initSelectAll === 'function') initSelectAll(list);

  syncPlatformDetails();
  updateCounters();
  return { updateCounters: updateCounters, syncPlatformDetails: syncPlatformDetails };
}
