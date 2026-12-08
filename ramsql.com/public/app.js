(function () {
  'use strict';
  var reduce = matchMedia('(prefers-reduced-motion: reduce)').matches;

  /* nav */
  var nav = document.getElementById('nav');
  addEventListener('scroll', function () { nav.classList.toggle('solid', scrollY > 30); }, { passive: true });

  /* reveal */
  var io = new IntersectionObserver(function (es) {
    es.forEach(function (e) { if (e.isIntersecting) { e.target.classList.add('in'); io.unobserve(e.target); } });
  }, { threshold: 0.12 });
  document.querySelectorAll('.reveal').forEach(function (n) { io.observe(n); });

  /* counters */
  function count(el) {
    var to = parseFloat(el.dataset.count), dec = +(el.dataset.dec || 0), suf = el.dataset.suffix || '';
    var t0 = performance.now(), dur = reduce ? 1 : 1800;
    (function tick(t) {
      var p = Math.min(1, (t - t0) / dur), v = to * (1 - Math.pow(1 - p, 4));
      el.innerHTML = v.toFixed(dec) + suf;
      if (p < 1) requestAnimationFrame(tick);
    })(t0);
  }
  var cio = new IntersectionObserver(function (es) {
    es.forEach(function (e) { if (e.isIntersecting) { count(e.target); cio.unobserve(e.target); } });
  });
  document.querySelectorAll('[data-count]').forEach(function (n) { cio.observe(n); });

  /* benchmark data: every value is copied from the dbMeter CI run in its `href` (queries/s, medians of three 60 s trials) */
  var fmt = function (n) { return n >= 100 ? Math.round(n).toLocaleString('en-US') : n.toFixed(n < 10 ? 1 : 0); };
  var DATA = {
    cacheproof: {
      scale: 'log',
      href: 'https://github.com/benor1470/dbMeter/actions/runs/47993573496',
      note: 'RamSQL 0.4.9, 14 BI query templates at random, fresh parameters and an independently verified answer for every execution. IRDB with its subquery cache on, PostgreSQL 18.3, same runner. Logarithmic bars.',
      rows: [
        ['Mix, 1M rows, 1 client', [['RamSQL', 655.8, 'us'], ['IRDB', 203.1, 'them'], ['PostgreSQL', 12.1, 'them']], '3.23\u00d7'],
        ['Mix, 1M rows, 8 clients', [['RamSQL', 1293.5, 'us'], ['IRDB', 309.1, 'them'], ['PostgreSQL', 18.5, 'them']], '4.18\u00d7'],
        ['48 clients on 4 vCPUs', [['RamSQL', 1291.9, 'us'], ['IRDB', 326.0, 'them'], ['PostgreSQL', 43.8, 'them']], '3.96\u00d7'],
        ['Skewed data, 8 clients', [['RamSQL', 1272.8, 'us'], ['IRDB', 283.9, 'them'], ['PostgreSQL', 16.6, 'them']], '4.48\u00d7'],
        ['4M rows, 8 clients', [['RamSQL', 238.1, 'us'], ['IRDB', 97.7, 'them'], ['PostgreSQL', 5.6, 'them']], '2.44\u00d7']
      ]
    },
    bi: {
      scale: 'log',
      href: 'https://github.com/benor1470/dbMeter/actions/runs/47901464317',
      note: 'RamSQL 0.4.8 on the reviewers\u2019 original BI queries, 8 clients, every result checked, no application read cache. IRDB with its result cache enabled. Logarithmic bars.',
      rows: [
        ['Full 19-query BI mix', [['RamSQL', 2485.04, 'us'], ['IRDB', 86.44, 'them'], ['PostgreSQL', 3.25, 'them']], '28.7\u00d7'],
        ['Sales mix, 1M rows', [['RamSQL', 6141.6, 'us'], ['IRDB', 434.89, 'them'], ['PostgreSQL', 7.36, 'them']], '14.1\u00d7'],
        ['Sales mix, 5M rows', [['RamSQL', 691.85, 'us'], ['IRDB', 85.3, 'them'], ['PostgreSQL', 1.51, 'them']], '8.1\u00d7']
      ]
    },
    scale: {
      scale: 'log',
      href: 'https://github.com/benor1470/dbMeter/actions/runs/47901464317',
      note: 'RamSQL 0.4.8, size-scaling cases at 1,000,000 rows, 8 clients over JDBC, every result checked. Logarithmic bars.',
      rows: [
        ['Primary-key lookup', [['RamSQL', 880195.02, 'us'], ['PostgreSQL', 169228.55, 'them'], ['IRDB', 1450.55, 'them']], '5.2\u00d7'],
        ['Filtered scan', [['RamSQL', 4101.34, 'us'], ['IRDB', 695.79, 'them'], ['PostgreSQL', 72.23, 'them']], '5.9\u00d7'],
        ['Top-N sort', [['RamSQL', 4706.78, 'us'], ['IRDB', 37.87, 'them'], ['PostgreSQL', 32.9, 'them']], '124\u00d7']
      ]
    }
  };

  var chart = document.getElementById('chart'), noteEl = document.getElementById('chart-note');
  function render(key) {
    var d = DATA[key], html = '';
    d.rows.forEach(function (r) {
      var vals = r[1].map(function (b) { return b[1]; }), max = Math.max.apply(null, vals);
      html += '<div class="row"><h4>' + r[0] + '<em>' + r[2] + '</em></h4>';
      r[1].forEach(function (b) {
        var w = d.scale === 'log' ? Math.max(2, (Math.log10(b[1] * 10) / Math.log10(max * 10)) * 100) : (b[1] / max) * 100;
        html += '<div class="bar"><span>' + b[0] + '</span><div class="track"><div class="fill ' + b[2] + '" data-w="' + w.toFixed(2) + '"></div></div><b>' + (b[2] === 'tgt' ? '\u2265 ' : '') + fmt(b[1]) + '</b></div>';
      });
      html += '</div>';
    });
    chart.innerHTML = html;
    noteEl.textContent = d.note + ' ';
    var src = document.createElement('a');
    src.href = d.href; src.textContent = 'CI evidence ↗';
    noteEl.appendChild(src);
    requestAnimationFrame(function () {
      requestAnimationFrame(function () {
        chart.querySelectorAll('.fill').forEach(function (f, i) {
          f.style.transitionDelay = (i * 60) + 'ms';
          f.style.width = f.dataset.w + '%';
        });
      });
    });
  }
  var started = false;
  new IntersectionObserver(function (es, o) {
    if (es[0].isIntersecting && !started) { started = true; render('cacheproof'); o.disconnect(); }
  }, { threshold: 0.25 }).observe(chart);
  document.querySelectorAll('.tab').forEach(function (t) {
    t.addEventListener('click', function () {
      document.querySelectorAll('.tab').forEach(function (x) { x.classList.remove('active'); });
      t.classList.add('active');
      started = true;
      render(t.dataset.tab);
    });
  });

  /* terminal typing */
  var out = document.getElementById('term-out');
  var script = [
    ['<span class="m">$</span> ramsql --machine-capacity --memory-budget 8589934592 \\\n    --os-headroom 1073741824 --table-rows 1000000,131072,... \\\n    --work-rows 262144 --max-clients 56 --workers 4\n', 1],
    ['<span class="m">{ ...excerpt</span>\n  <span class="k">"available_physical"</span>: <span class="s">15559868416</span>,\n  <span class="k">"process_budget_bytes"</span>: <span class="s">8589934592</span>,\n  <span class="k">"backing_bytes"</span>: <span class="s">5752162320</span>,\n  <span class="k">"query_workspace_bytes"</span>: <span class="s">1019215872</span>,\n  <span class="k">"client_metadata_bytes"</span>: <span class="s">77701120</span>,\n  <span class="k">"startup_region_bytes"</span>: <span class="s">6885781504</span>,\n  <span class="k">"startup_fits"</span>: <span class="t">true</span>,\n  <span class="k">"pressure"</span>: <span class="t">false</span>,\n  <span class="k">"read_workers"</span>: <span class="s">4</span>\n<span class="m">}</span>\n\n', 0],
    ['<span class="m"># 6.9 GB charged at startup, inside an 8 GiB grant it never exceeds.</span>\n<span class="m">$</span> <span class="caret"></span>', 0]
  ];
  function type() {
    var i = 0, html = '';
    out.innerHTML = '<span class="caret"></span>';
    (function step() {
      if (i >= script.length) return;
      var s = script[i++];
      if (!s[1] || reduce) { html += s[0]; out.innerHTML = html; return setTimeout(step, reduce ? 0 : 450); }
      var toks = s[0].match(/<[^>]+>|&[a-z]+;|[\s\S]/g), n = 0;
      (function ch() {
        n++;
        while (n < toks.length && /^</.test(toks[n - 1])) n++;
        out.innerHTML = html + toks.slice(0, n).join('') + '<span class="caret"></span>';
        if (n < toks.length) setTimeout(ch, 16); else { html += s[0]; setTimeout(step, 350); }
      })();
    })();
  }
  var ran = false;
  new IntersectionObserver(function (es, o) {
    if (es[0].isIntersecting && !ran) { ran = true; type(); o.disconnect(); }
  }, { threshold: 0.4 }).observe(document.getElementById('term'));

  /* background: memory-cell lattice with data pulses */
  var cv = document.getElementById('bg'), cx = cv.getContext('2d'), W, H, cells = [], pulses = [], mx = -999, my = -999, G = 56;
  function size() {
    var dpr = Math.min(2, devicePixelRatio || 1);
    W = cv.width = innerWidth * dpr; H = cv.height = innerHeight * dpr;
    cx.setTransform(dpr, 0, 0, dpr, 0, 0);
    W = innerWidth; H = innerHeight;
    cells = [];
    for (var y = G / 2; y < H; y += G) for (var x = G / 2; x < W; x += G) cells.push({ x: x, y: y, a: Math.random() * 6.28, s: .4 + Math.random() * .9 });
  }
  addEventListener('resize', size);
  addEventListener('mousemove', function (e) { mx = e.clientX; my = e.clientY; }, { passive: true });
  size();
  function frame(t) {
    cx.clearRect(0, 0, W, H);
    var sy = scrollY;
    for (var i = 0; i < cells.length; i++) {
      var c = cells[i], d = Math.hypot(c.x - mx, c.y - my), near = Math.max(0, 1 - d / 220);
      var al = .05 + .05 * Math.sin(t / 1200 * c.s + c.a) + near * .55;
      cx.fillStyle = near > .05 ? 'rgba(56,232,255,' + al + ')' : 'rgba(150,160,200,' + al + ')';
      var r = 1.1 + near * 2.2;
      cx.fillRect(c.x - r, c.y - r - (sy * .05) % G, r * 2, r * 2);
    }
    if (Math.random() < .08 && pulses.length < 14) {
      var horiz = Math.random() < .5;
      pulses.push({ h: horiz, p: Math.floor(Math.random() * (horiz ? H : W) / G) * G + G / 2, v: 0, sp: 4 + Math.random() * 6, len: 90 + Math.random() * 120 });
    }
    pulses = pulses.filter(function (p) {
      p.v += p.sp;
      var max = p.h ? W : H;
      if (p.v - p.len > max) return false;
      var g = p.h ? cx.createLinearGradient(p.v - p.len, 0, p.v, 0) : cx.createLinearGradient(0, p.v - p.len, 0, p.v);
      g.addColorStop(0, 'rgba(123,92,255,0)'); g.addColorStop(1, 'rgba(56,232,255,.65)');
      cx.strokeStyle = g; cx.lineWidth = 1.5; cx.beginPath();
      if (p.h) { cx.moveTo(p.v - p.len, p.p); cx.lineTo(p.v, p.p); } else { cx.moveTo(p.p, p.v - p.len); cx.lineTo(p.p, p.v); }
      cx.stroke();
      return true;
    });
    if (!reduce) requestAnimationFrame(frame);
  }
  requestAnimationFrame(frame);
})();
