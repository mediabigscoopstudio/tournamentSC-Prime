/* Admin Storage screen: row selection + the typed-DELETE confirmation gate.

   The server re-checks everything (permissions, blocks, warnings, the typed
   word); this script only makes the screen pleasant, never safe. */
(function () {
  function bytes(n) {
    var u = ['B', 'KB', 'MB', 'GB', 'TB'], i = 0;
    while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
    return (i === 0 ? Math.round(n) : n.toFixed(1)) + ' ' + u[i];
  }

  /* ---- the file table: select rows, "select all matching", sticky bar ---- */
  var form = document.getElementById('storage-form');
  if (form) {
    var boxes = function () { return form.querySelectorAll('input[name=refs]:not(:disabled)'); };
    var bar = document.getElementById('selection-bar');
    var text = document.getElementById('selection-text');
    var matching = document.getElementById('select-matching');
    var matchBtn = document.getElementById('select-matching-btn');
    var note = document.getElementById('matching-note');
    var pageBox = document.getElementById('select-page');
    var total = parseInt(form.dataset.total || '0', 10);

    function refresh() {
      var n = 0, size = 0;
      boxes().forEach(function (b) { if (b.checked) { n++; size += parseInt(b.dataset.size || '0', 10); } });
      var all = matching.value === '1';
      bar.hidden = !(n || all);
      text.textContent = all ? (total + ' selected (all matching) · ' + form.dataset.totalHuman)
                             : (n + ' selected · ' + bytes(size));
      if (matchBtn) matchBtn.hidden = all || !(n && n === boxes().length);
      if (note) { note.hidden = !all; note.textContent = all ? 'All ' + total + ' matching files are selected.' : ''; }
    }
    form.addEventListener('change', function (e) {
      if (e.target === pageBox) { boxes().forEach(function (b) { b.checked = pageBox.checked; }); }
      if (e.target.name === 'refs' || e.target === pageBox) { matching.value = '0'; }
      refresh();
    });
    if (matchBtn) matchBtn.addEventListener('click', function () { matching.value = '1'; refresh(); });
    refresh();
  }

  /* ---- typed-DELETE gate (confirm page and orphan page) ---- */
  document.querySelectorAll('[data-confirm-form]').forEach(function (f) {
    var input = f.querySelector('[data-confirm-text]');
    var buttons = f.querySelectorAll('[data-confirm-btn]');
    var acks = f.querySelectorAll('[data-ack]');
    var pageBox = f.querySelector('#select-page');
    function gate() {
      var ok = input && input.value === 'DELETE' && !f.dataset.blocked;
      acks.forEach(function (a) { if (!a.checked) ok = false; });
      buttons.forEach(function (b) { b.disabled = !ok; });
    }
    if (input) input.addEventListener('input', gate);
    acks.forEach(function (a) { a.addEventListener('change', gate); });
    if (pageBox) pageBox.addEventListener('change', function () {
      f.querySelectorAll('input[name=paths]').forEach(function (b) { b.checked = pageBox.checked; });
    });
    gate();
  });
})();
