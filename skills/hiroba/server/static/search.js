// "/" focuses the card search box (Today and the Inbox listings), unless the reader is typing somewhere.
// Escape in the box leaves it. The search itself is a plain GET form: it works without this file.
(function () {
  var q = document.getElementById('q');
  if (!q) return;
  document.addEventListener('keydown', function (e) {
    var a = document.activeElement, t = a && a.tagName;
    if (e.key === 'Escape' && a === q) { q.blur(); return; }
    if (e.key !== '/' || e.metaKey || e.ctrlKey || e.altKey) return;
    if (a && (/^(INPUT|TEXTAREA|SELECT)$/.test(t) || a.isContentEditable)) return;
    if (document.body.classList.contains('editing') || document.body.classList.contains('nav-open')) return;
    e.preventDefault();
    q.focus();
    q.select();
  });
})();
