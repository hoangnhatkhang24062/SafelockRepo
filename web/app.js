(function () {
  // copy repo URL
  document.querySelectorAll('[data-copy]').forEach(function (btn) {
    btn.addEventListener('click', function () {
      var text = btn.getAttribute('data-copy');
      var done = function () {
        var old = btn.textContent;
        btn.textContent = 'Đã copy ✓';
        setTimeout(function () { btn.textContent = old; }, 1400);
      };
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).then(done, fallback);
      } else {
        fallback();
      }
      function fallback() {
        var ta = document.createElement('textarea');
        ta.value = text;
        document.body.appendChild(ta);
        ta.select();
        try { document.execCommand('copy'); done(); } catch (e) {}
        document.body.removeChild(ta);
      }
    });
  });

  // search
  var q = document.getElementById('q');
  if (q) {
    var cards = Array.prototype.slice.call(document.querySelectorAll('#list .pkg'));
    var none = document.getElementById('none');
    var count = document.getElementById('count');
    q.addEventListener('input', function () {
      var term = q.value.trim().toLowerCase();
      var shown = 0;
      cards.forEach(function (c) {
        var hit = !term || c.getAttribute('data-search').indexOf(term) !== -1;
        c.classList.toggle('hidden', !hit);
        if (hit) shown++;
      });
      if (count) count.textContent = shown;
      if (none) none.classList.toggle('hidden', shown !== 0 || cards.length === 0);
    });
  }
})();
