// Offer a thread when the message gets too long for a ticked platform that
// posts threads -- or when it fits but the hashtags would not, which without a
// thread are dropped there. The server decides per platform at send time;
// this only says when the choice matters.
function initAutoThreadOffer(options) {
  const box = document.getElementById('auto-thread-offer');
  if (!box) return null;
  const why = document.getElementById('auto-thread-why');
  const tick = document.getElementById('auto_thread');
  const textarea = options.textarea;
  const tagsInput = options.tagsInput;
  const isActive = options.isActive || function () { return true; };
  const limits = JSON.parse(box.dataset.limits || '{}');

  function count(text) {
    return typeof countGraphemes === 'function' ? countGraphemes(text) : [...text].length;
  }

  function tagLine() {
    if (!tagsInput) return '';
    return tagsInput.value.split(/[\s,]+/).map(function (t) { return t.replace(/^#+/, '').replace(/[^0-9A-Za-z_]/g, ''); })
      .filter(Boolean).map(function (t) { return '#' + t; }).join(' ');
  }

  function update() {
    const text = textarea ? textarea.value.trim() : '';
    const ticked = Array.from(document.querySelectorAll('input[name="platforms"]:checked')).map(function (el) { return el.value; });
    const tooLong = [];
    const tagsOver = [];
    const line = tagLine();
    ticked.forEach(function (key) {
      const rule = limits[key];
      if (!rule || !text) return;
      const n = count(text);
      if (n > rule.limit) tooLong.push(rule.name + ' (' + n + '/' + rule.limit + ')');
      else if (line && rule.hashtags && count(text + '\n\n' + line) > rule.limit) tagsOver.push(rule.name);
    });
    const marked = typeof threadParts === 'function' && threadParts(text);
    const show = isActive() && !marked && (tooLong.length || tagsOver.length);
    // A ticked box stays visible, so the choice is never hidden from view.
    box.hidden = !show && !(tick && tick.checked && isActive());
    const parts = [];
    if (tooLong.length) parts.push('Too long for ' + tooLong.join(', ') + '. Without a thread it would be refused there.');
    if (tagsOver.length) parts.push('The hashtags do not all fit on ' + tagsOver.join(', ') + '; without a thread the ones that do not fit are left off there.');
    if (marked) { tooLong.length = 0; tagsOver.length = 0; parts.length = 0; parts.push('The "---" lines make this a thread of ' + marked.length + ' posts.'); }
    why.textContent = parts.join(' ') || 'It fits everywhere ticked, so it goes out as one post.';
  }

  [textarea, tagsInput].forEach(function (el) { if (el) el.addEventListener('input', update); });
  document.querySelectorAll('input[name="platforms"]').forEach(function (el) { el.addEventListener('change', update); });
  if (tick) tick.addEventListener('change', update);
  update();
  return { update: update };
}
