// The Sessions pages (/board and /board/<x>): keep the list and the pane current without a reload, send the
// compose box, and step through the list with j and k.
(function () {
  const $ = id => document.getElementById(id);
  const busy = () => { const b = $('say-body'); return (b && b.value) || (document.activeElement && document.activeElement !== document.body); };
  const lay = () => document.querySelector('.lay.bd');
  let running = false;

  function mark(list, cur) {
    list.querySelectorAll('.srow').forEach(a => {
      if (a.dataset.k === cur) a.setAttribute('aria-current', 'page'); else a.removeAttribute('aria-current');
    });
  }

  // Swap what changed, in place: the page keeps its scroll, so does the list, and so does the message log.
  function swap(doc) {
    const root = lay(), fresh = doc.querySelector('.lay.bd');
    if (!root || !fresh) return;
    const list = root.querySelector('.slist'), nlist = fresh.querySelector('.slist');
    const pane = root.querySelector('.spane'), npane = fresh.querySelector('.spane');
    if (!list || !nlist || !pane || !npane) return;
    const cur = root.dataset.cur, x = scrollX, y = scrollY, ls = list.scrollTop;
    const log = pane.querySelector('.msgs'), lt = log ? log.scrollTop : 0;
    if (list.innerHTML !== nlist.innerHTML) {
      const q = list.querySelector('details.quiet'), wasOpen = !!(q && q.open);
      list.innerHTML = nlist.innerHTML;
      const nq = list.querySelector('details.quiet');
      if (nq && wasOpen) nq.open = true;
      mark(list, cur);   // the list is drawn for the default session; the pane may be showing another
    }
    // /board opens on whichever session needs you: when that changes, the pane stays where the reader is.
    if (npane.dataset.cur === cur && pane.innerHTML !== npane.innerHTML) pane.innerHTML = npane.innerHTML;
    scrollTo(x, y);
    list.scrollTop = ls;
    const log2 = pane.querySelector('.msgs');
    if (log2) log2.scrollTop = lt;
  }

  async function refresh(force) {
    if (running || (!force && (busy() || document.hidden))) return;
    running = true;
    try {
      const r = await fetch(location.pathname + location.search, {credentials: 'same-origin', headers: {Accept: 'text/html'}});
      if (!r.ok || r.redirected) return;   // gone, forgotten or signed out: leave what the reader has
      const doc = new DOMParser().parseFromString(await r.text(), 'text/html');
      if (force || !busy()) swap(doc);
    } catch (_) { /* offline: try again next time */ } finally { running = false; }
  }
  setInterval(() => refresh(false), 20000);

  document.addEventListener('submit', async e => {
    if (e.target.id !== 'say') return;
    e.preventDefault();
    const body = $('say-body'), st = $('say-st');
    if (!body.value.trim()) return;
    const r = await fetch('/api/say', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({to: $('say-to').value, body: body.value, urgent: $('say-urgent').checked})});
    if (r.ok) { body.value = ''; st.textContent = ''; refresh(true); return; }
    const t = await r.text();
    let m = t;
    try { m = JSON.parse(t).message || t; } catch (_) {}
    st.textContent = m;
  });

  document.addEventListener('keydown', e => {
    if ((e.key !== 'j' && e.key !== 'k') || e.metaKey || e.ctrlKey || e.altKey) return;
    if (/TEXTAREA|INPUT|SELECT/.test(document.activeElement.tagName) || !lay()) return;
    const rows = [...document.querySelectorAll('.bd .slist .srow')].filter(a => a.offsetParent !== null);
    const i = rows.findIndex(a => a.dataset.k === lay().dataset.cur);
    const n = rows[e.key === 'j' ? i + 1 : i - 1];
    if (n) { e.preventDefault(); location.href = n.href; }
  });
})();
