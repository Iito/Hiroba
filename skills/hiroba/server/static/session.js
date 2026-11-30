// One session's page: send the compose box, and reload now and then so the timeline stays current.
(function () {
  const body = document.getElementById('say-body'), st = document.getElementById('say-st');
  const busy = () => (body && body.value) || (document.activeElement && document.activeElement !== document.body);
  setInterval(() => { if (!busy()) location.reload(); }, 20000);
  const form = document.getElementById('say');
  if (!form) return;
  form.addEventListener('submit', async e => {
    e.preventDefault();
    if (!body.value.trim()) return;
    const r = await fetch('/api/say', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({to: document.getElementById('say-to').value, body: body.value,
                            urgent: document.getElementById('say-urgent').checked})});
    if (r.ok) { body.value = ''; location.reload(); return; }
    const t = await r.text();
    let m = t;
    try { m = JSON.parse(t).message || t; } catch (_) {}
    st.textContent = m;
  });
})();
