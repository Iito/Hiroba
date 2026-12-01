// The Home Screen app on a touch device (display-mode: standalone). iOS gives such an app neither
// pull-to-refresh nor Safari's swipe back from the left edge, so both are made here. In a browser tab
// or on a mouse-only machine nothing is registered and Safari keeps its own gestures.
(function () {
  var standalone = (window.matchMedia && matchMedia('(display-mode: standalone)').matches) || navigator.standalone === true;
  var touch = ('ontouchstart' in window) || navigator.maxTouchPoints > 0;
  if (!standalone || !touch) return;

  var PULL = 70;   // px down, from the top of the page, that reloads it
  var EDGE = 20;   // px from the left edge where a back swipe may start
  var SWIPE = 80;  // px right that goes back
  var SLOP = 10;   // px before the gesture is classified as a pull, a back swipe or neither
  var g = null, ind = null;

  function body() { return document.body; }
  function top() { return (document.scrollingElement || document.documentElement).scrollTop; }
  // A menu, the diagram viewer or the editor is open: a swipe belongs to it.
  function overlay() {
    var b = body();
    return b.classList.contains('nav-open') || b.classList.contains('editing') || !!document.querySelector('.mz');
  }
  function typing() {
    var a = document.activeElement;
    return !!a && (/^(INPUT|TEXTAREA|SELECT)$/.test(a.tagName) || a.isContentEditable === true);
  }
  // Something a reload would throw away: a typed note, a picked option, a finding's Undo.
  function unsaved() {
    var f = document.querySelectorAll('input[type=text],input[type=search],input:not([type]),textarea');
    for (var i = 0; i < f.length; i++) if (f[i].value && f[i].value !== f[i].defaultValue) return true;
    return !!document.querySelector('.opt.sel,.fr.sent');
  }
  // The touch landed on a text box (the search box, a note): placing the cursor or selecting text is not a gesture.
  function onField(el) {
    for (; el; el = el.parentElement) if (/^(INPUT|TEXTAREA|SELECT)$/.test(el.tagName)) return true;
    return false;
  }
  // The touch started inside something that scrolls on its own and is not at its start.
  function inner(el, prop) {
    for (; el && el !== document.body && el !== document.documentElement; el = el.parentElement) if (el[prop] > 0) return true;
    return false;
  }
  function bar() {
    if (!ind) {
      ind = document.createElement('div');
      ind.id = 'ptr';
      ind.setAttribute('aria-hidden', 'true');
      body().appendChild(ind);
    }
    return ind;
  }
  function paint(dy) {
    var e = bar(), ready = dy >= PULL;
    e.textContent = ready ? 'Release to refresh' : 'Pull to refresh';
    e.style.opacity = String(Math.min(1, dy / PULL));
    e.style.transform = 'translate(-50%,' + (Math.min(dy, PULL * 1.5) * 0.6 - 30) + 'px)';
  }
  function hide() { if (ind) { ind.style.opacity = '0'; ind.style.transform = 'translate(-50%,-40px)'; } }
  function menu() {
    var ho = document.getElementById('ho');
    if (ho && !body().classList.contains('nav-open')) ho.click();
  }

  document.addEventListener('touchstart', function (e) {
    g = null;
    if (e.touches.length !== 1 || overlay() || onField(e.target) || ind && ind.dataset.busy) return;
    var t = e.touches[0];
    g = { x: t.clientX, y: t.clientY, dx: 0, dy: 0, mode: '', edge: t.clientX <= EDGE, el: e.target,
          atTop: top() <= 0 && !inner(e.target, 'scrollTop') };
  }, { passive: true });

  document.addEventListener('touchmove', function (e) {
    if (!g) return;
    if (e.touches.length !== 1) { g = null; hide(); return; }  // a second finger: a pinch, not ours
    var t = e.touches[0];
    g.dx = t.clientX - g.x; g.dy = t.clientY - g.y;
    if (!g.mode) {
      if (Math.abs(g.dx) < SLOP && Math.abs(g.dy) < SLOP) return;
      if (g.edge && g.dx > 0 && Math.abs(g.dx) > Math.abs(g.dy) && !inner(g.el, 'scrollLeft')) g.mode = 'back';
      else if (g.atTop && g.dy > 0 && Math.abs(g.dy) > Math.abs(g.dx) && !typing() && !unsaved()) g.mode = 'pull';
      else g.mode = 'none';
    }
    if (g.mode === 'pull') {
      if (top() > 0) { g = null; hide(); return; }  // the page scrolled after all
      paint(g.dy);
    }
  }, { passive: true });

  document.addEventListener('touchend', function () {
    var s = g; g = null;
    if (!s) return;
    if (s.mode === 'pull') {
      if (s.dy >= PULL && !typing() && !overlay()) {
        var e = bar();
        e.dataset.busy = '1';
        e.textContent = 'Refreshing…';
        e.style.transform = 'translate(-50%,' + (PULL * 0.6 - 30) + 'px)';
        location.reload();
      } else hide();
    } else if (s.mode === 'back' && s.dx >= SWIPE && Math.abs(s.dy) <= s.dx / 2 && !overlay()) {
      if (history.length > 1) history.back(); else menu();
    }
  }, { passive: true });

  document.addEventListener('touchcancel', function () { g = null; hide(); }, { passive: true });
})();
