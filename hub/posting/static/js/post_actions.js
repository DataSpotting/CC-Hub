// Buttons that act on one post: Delete (cancel a pending post) and Remove
// (drop a cancelled one for good). Shared by the Dashboard and Scheduled.

// POST and return the JSON answer, or null after telling the operator why not.
async function postAction(url, body) {
  const response = await fetch(url, {
    method: 'POST', body: body || null, headers: { 'Accept': 'application/json' },
  });
  const data = await response.json().catch(function () { return {}; });
  if (!response.ok) {
    alert(data.error || ('Request failed with ' + response.status));
    return null;
  }
  return data;
}

function initPostActions() {
  document.querySelectorAll('[data-cancel]').forEach(function (button) {
    button.addEventListener('click', async function () {
      // Deleting the managed head does not just drop one post -- it turns the
      // whole quote schedule off, so say so before it happens.
      const message = button.dataset.automation
        ? 'This is the quote schedule\'s next post. Deleting it turns the ' +
          'whole schedule off, not just this one post. Carry on?'
        : 'Delete this scheduled post? It will not be sent. It stays under ' +
          'Recently finished on the Dashboard, marked cancelled, until you remove it.';
      if (!confirm(message)) return;
      if (await postAction('/api/posts/' + button.dataset.cancel + '/cancel')) {
        window.location.reload();
      }
    });
  });

  document.querySelectorAll('[data-remove]').forEach(function (button) {
    button.addEventListener('click', async function () {
      if (!confirm('Remove this cancelled post for good? This cannot be undone.')) return;
      if (await postAction('/api/posts/' + button.dataset.remove + '/delete')) {
        window.location.reload();
      }
    });
  });
}
