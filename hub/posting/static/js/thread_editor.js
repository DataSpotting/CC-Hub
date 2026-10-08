// The thread editor: boxes added and removed, each counted against the
// tightest ticked platform that posts threads. Built with elements, never
// innerHTML: the text is whatever the operator typed or pasted.
function initThreadEditor(root) {
  if (!root) return null;
  const list = root.querySelector('#thread-parts');
  const limits = JSON.parse(root.dataset.limits || '{}');
  const numbered = root.querySelector('input[name="thread_numbered"]');
  // Room the server keeps for " 999/999" when numbering.
  const NUMBER_ROOM = 8;

  function tightest() {
    const ticked = Array.from(document.querySelectorAll('input[name="platforms"]:checked'))
      .map(function (el) { return el.value; })
      .filter(function (key) { return key in limits; });
    if (!ticked.length) return null;
    let best = null;
    ticked.forEach(function (key) {
      if (best === null || limits[key].limit < best.limit) best = { key: key, name: limits[key].name, limit: limits[key].limit };
    });
    return best;
  }

  function count(text) {
    return typeof countGraphemes === 'function' ? countGraphemes(text) : [...text].length;
  }

  // Per-post hashtags matter where the platform uses tags, the topic only on
  // Threads; a box for neither is hidden rather than offered and ignored.
  function ticked() {
    return Array.from(document.querySelectorAll('input[name="platforms"]:checked'))
      .map(function (el) { return el.value; })
      .filter(function (key) { return key in limits; });
  }

  function relabel() {
    const boxes = Array.from(list.querySelectorAll('.thread-part'));
    const limit = tightest();
    const chosen = ticked();
    const anyTags = !chosen.length || chosen.some(function (key) { return limits[key].hashtags; });
    const anyTopic = !chosen.length || chosen.some(function (key) { return limits[key].topic; });
    boxes.forEach(function (box) {
      box.querySelector('.thread-tags').hidden = !anyTags;
      box.querySelector('.thread-topic').hidden = !anyTopic;
    });
    boxes.forEach(function (box, i) {
      const area = box.querySelector('textarea');
      area.setAttribute('aria-label', 'Post ' + (i + 1) + ' of the thread');
      const counter = box.querySelector('.thread-count');
      const n = count(area.value.trim());
      if (!limit) { counter.textContent = n + ' characters'; counter.className = 'thread-count small muted'; return; }
      const room = limit.limit - (numbered && numbered.checked ? NUMBER_ROOM : 0);
      const over = n > room;
      counter.textContent = n + '/' + room + ' for ' + limit.name + (over ? ' -- will be split into ' + Math.ceil(n / room) + '+ posts there' : '');
      counter.className = 'thread-count small ' + (over ? 'thread-over' : 'muted');
      box.querySelector('[data-thread-remove]').disabled = boxes.length <= 2;
    });
    root.dispatchEvent(new CustomEvent('thread-changed', { bubbles: true }));
  }

  function addPart(text, after) {
    const item = document.createElement('li');
    item.className = 'thread-part';
    const area = document.createElement('textarea');
    area.name = 'thread_part';
    area.rows = 3;
    area.value = text || '';
    const extra = document.createElement('div');
    extra.className = 'thread-part-extra';
    function labelled(className, text, name, placeholder, maxLength) {
      const label = document.createElement('label');
      label.className = className + ' small';
      label.append(text + ' ');
      const input = document.createElement('input');
      input.type = 'text';
      input.name = name;
      input.placeholder = placeholder;
      if (maxLength) input.maxLength = maxLength;
      label.append(input);
      return label;
    }
    const photos = document.createElement('span');
    photos.className = 'thread-photos small muted';
    extra.append(
      labelled('thread-tags', 'Hashtags for this post', 'thread_tags', '#economy #markets'),
      labelled('thread-topic', 'Threads topic', 'thread_topic', 'Economy', 50),
      photos
    );
    const foot = document.createElement('div');
    foot.className = 'thread-part-foot';
    const counter = document.createElement('span');
    counter.className = 'thread-count small muted';
    const remove = document.createElement('button');
    remove.type = 'button';
    remove.className = 'btn btn-sm';
    remove.textContent = 'Remove';
    remove.setAttribute('data-thread-remove', '');
    foot.append(counter, remove);
    item.append(area, extra, foot);
    if (after) after.after(item); else list.append(item);
    relabel();
    return area;
  }

  list.addEventListener('input', relabel);
  list.addEventListener('click', function (event) {
    const button = event.target.closest('[data-thread-remove]');
    if (!button || list.children.length <= 2) return;
    button.closest('.thread-part').remove();
    relabel();
  });
  root.querySelector('#thread-add').addEventListener('click', function () { addPart('').focus(); });
  root.querySelector('#thread-split').addEventListener('click', function () {
    // Every box that holds more than one paragraph becomes one box per paragraph.
    Array.from(list.querySelectorAll('.thread-part')).forEach(function (box) {
      const area = box.querySelector('textarea');
      const paragraphs = area.value.split(/\n\s*\n/).map(function (p) { return p.trim(); }).filter(Boolean);
      if (paragraphs.length < 2) return;
      area.value = paragraphs[0];
      let anchor = box;
      paragraphs.slice(1).forEach(function (p) { anchor = addPart(p, anchor).closest('.thread-part'); });
    });
    // Empty boxes left over are dropped, keeping at least two.
    Array.from(list.querySelectorAll('.thread-part')).forEach(function (box) {
      if (list.children.length > 2 && !box.querySelector('textarea').value.trim()) box.remove();
    });
    relabel();
  });
  if (numbered) numbered.addEventListener('change', relabel);
  document.querySelectorAll('input[name="platforms"]').forEach(function (el) { el.addEventListener('change', relabel); });
  relabel();
  return { relabel: relabel };
}
