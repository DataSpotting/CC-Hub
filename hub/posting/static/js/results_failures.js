/* The failed posts page: the Retry buttons. */
(function () {
  'use strict';

  document.querySelectorAll('[data-retry]').forEach(function (b) {
    b.addEventListener('click', async function () {
      if (!confirm('Retry this post? Only platforms that have not already succeeded are tried again.')) return;
      b.disabled = true;
      const response = await fetch('/api/posts/' + b.dataset.retry + '/retry', { method: 'POST', headers: { Accept: 'application/json' } });
      const data = await response.json().catch(function () { return {}; });
      if (!response.ok) {
        alert(data.error || ('Request failed with ' + response.status));
        b.disabled = false;
        return;
      }
      window.location.reload();
    });
  });
}());
