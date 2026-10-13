/* The failures page: a bar per day of failed posts, and the Retry buttons. */
(function () {
  'use strict';

  const days = JSON.parse(document.getElementById('fail-days').textContent || '[]');
  const canvas = document.getElementById('ch-fail');
  if (canvas && days.length && window.Chart) {
    const style = getComputedStyle(document.documentElement);
    const grid = style.getPropertyValue('--mx-grid').trim();
    const ink = style.getPropertyValue('--muted').trim();
    new Chart(canvas, {
      type: 'bar',
      data: {
        labels: days.map(function (d) { return d.date; }),
        datasets: [{ label: 'Failed posts', data: days.map(function (d) { return d.count; }), backgroundColor: style.getPropertyValue('--s2').trim(), borderRadius: 4 }],
      },
      options: {
        responsive: true, maintainAspectRatio: false, animation: false,
        plugins: { legend: { display: false } },
        scales: {
          x: { grid: { color: grid }, ticks: { color: ink } },
          y: { beginAtZero: true, grid: { color: grid }, ticks: { color: ink, precision: 0 } },
        },
      },
    });
  } else if (canvas) {
    canvas.parentElement.replaceWith(Object.assign(document.createElement('p'), { className: 'muted', textContent: 'Nothing failed in this period.' }));
  }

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
