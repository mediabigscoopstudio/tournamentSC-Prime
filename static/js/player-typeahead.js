/* Player type-ahead for the organizer's "add player / add entrant" boxes.

   Attach with:  PlayerTypeahead.init(inputElement, searchUrl)

   As the organizer types a name it suggests existing player profiles — photo,
   name, a Verified / Unclaimed badge and a few career stats for the
   tournament's sport. Picking one stores that profile's id in a hidden
   `player_id` field so the entry is linked to the real career. Typing a
   different name afterwards clears the link; with nothing picked, the server
   creates (or reuses) an unclaimed profile for the typed name.

   Everything shown comes from the server as plain text and is inserted with
   textContent only — never innerHTML. */
(function () {
  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined && text !== null) n.textContent = text;
    return n;
  }

  function initials(name) {
    var parts = String(name || '').trim().split(/\s+/).filter(Boolean);
    return (parts.slice(0, 2).map(function (p) { return p.charAt(0); }).join('') || '?').toUpperCase();
  }

  function avatar(r) {
    var box = el('span', 'ptype__av');
    if (r.photo) {
      var img = document.createElement('img');
      img.src = r.photo;
      img.alt = '';
      img.loading = 'lazy';
      img.onerror = function () { box.textContent = initials(r.name); img.remove(); };
      box.appendChild(img);
    } else {
      box.textContent = initials(r.name);
    }
    return box;
  }

  function badge(r) {
    if (r.verified) return el('span', 'ptype__badge ptype__badge--ok', 'Verified');
    if (r.claimed) return el('span', 'ptype__badge', 'Player');
    return el('span', 'ptype__badge ptype__badge--soft', 'Unclaimed');
  }

  function meta(r) {
    var bits = [];
    if (r.city) bits.push(r.city);
    (r.chips || []).forEach(function (c) { bits.push(c); });
    return bits.join(' · ');
  }

  function init(input, url) {
    if (!input || input.dataset.ptBound) return;
    input.dataset.ptBound = '1';
    input.setAttribute('autocomplete', 'off');

    var wrap = el('div', 'ptype');
    input.parentNode.insertBefore(wrap, input);
    wrap.appendChild(input);

    var hidden = document.createElement('input');
    hidden.type = 'hidden';
    hidden.name = 'player_id';
    wrap.appendChild(hidden);

    var list = el('div', 'ptype__list');
    list.hidden = true;
    list.setAttribute('role', 'listbox');
    wrap.appendChild(list);

    var linked = el('div', 'ptype__linked');
    linked.hidden = true;
    wrap.appendChild(linked);

    var form = input.form;
    var timer = null, seq = 0, items = [], active = -1;

    function close() { list.hidden = true; active = -1; }

    function setActive(i) {
      var opts = list.querySelectorAll('.ptype__opt');
      opts.forEach(function (o, idx) { o.classList.toggle('is-active', idx === i); });
      active = i;
      if (opts[i] && opts[i].scrollIntoView) opts[i].scrollIntoView({ block: 'nearest' });
    }

    function unlink() {
      hidden.value = '';
      linked.hidden = true;
      linked.textContent = '';
    }

    function pick(r) {
      input.value = r.name;
      hidden.value = r.id;
      close();
      linked.textContent = '';
      linked.appendChild(avatar(r));
      var text = el('span', 'ptype__linked-t');
      text.appendChild(el('strong', null, 'Linked to ' + r.name));
      var m = meta(r);
      if (m) text.appendChild(el('small', null, m));
      linked.appendChild(text);
      var undo = el('button', 'ptype__undo', 'Use a new player instead');
      undo.type = 'button';
      undo.addEventListener('click', function () { unlink(); input.focus(); });
      linked.appendChild(undo);
      linked.hidden = false;
      var rating = form && form.querySelector('#id_rating');
      if (rating && r.rating && !rating.value) rating.value = r.rating;
    }

    function render(results, typed) {
      items = results;
      list.textContent = '';
      results.forEach(function (r, idx) {
        var opt = el('button', 'ptype__opt');
        opt.type = 'button';
        opt.setAttribute('role', 'option');
        opt.appendChild(avatar(r));
        var body = el('span', 'ptype__body');
        var top = el('span', 'ptype__top');
        top.appendChild(el('span', 'ptype__name', r.name));
        top.appendChild(badge(r));
        body.appendChild(top);
        var m = meta(r);
        if (m) body.appendChild(el('span', 'ptype__meta', m));
        opt.appendChild(body);
        opt.addEventListener('mousedown', function (e) { e.preventDefault(); pick(r); });
        opt.addEventListener('mouseenter', function () { setActive(idx); });
        list.appendChild(opt);
      });
      list.appendChild(el('div', 'ptype__new',
        results.length
          ? 'Not on the list? “' + typed + '” will be added as a new player.'
          : 'No existing profile — “' + typed + '” will be added as a new player.'));
      list.hidden = false;
      active = -1;
    }

    input.addEventListener('input', function () {
      if (hidden.value) unlink();           // edited after picking: no longer that profile
      var q = input.value.trim();
      if (timer) clearTimeout(timer);
      if (q.length < 2) { close(); return; }
      timer = setTimeout(function () {
        var mine = ++seq;
        fetch(url + '?q=' + encodeURIComponent(q), { credentials: 'same-origin' })
          .then(function (r) { return r.json(); })
          .then(function (data) {
            if (mine !== seq || hidden.value) return;       // a newer search or a pick superseded this
            render(data.results || [], q);
          })
          .catch(close);
      }, 200);
    });

    input.addEventListener('keydown', function (e) {
      if (list.hidden) return;
      var n = items.length;
      if (e.key === 'ArrowDown' && n) { e.preventDefault(); setActive((active + 1) % n); }
      else if (e.key === 'ArrowUp' && n) { e.preventDefault(); setActive((active - 1 + n) % n); }
      else if (e.key === 'Enter' && active >= 0) { e.preventDefault(); pick(items[active]); }
      else if (e.key === 'Escape') { close(); }
    });

    input.addEventListener('blur', function () { setTimeout(close, 150); });
    if (form) form.addEventListener('reset', function () { unlink(); close(); });
  }

  window.PlayerTypeahead = { init: init };
})();
