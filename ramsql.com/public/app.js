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
      href: 'https://github.com/benor1470/dbMeter/actions/runs/52402989849',
      note: 'RamSQL 0.5.2. 14 BI templates, fresh parameters and a verified answer every execution. IRDB is shown in the faster of its two setups. Log scale.',
      rows: [
        ['Mix, 1M rows, 1 client', [['RamSQL', 602.75, 'us'], ['DuckDB', 211.41, 'them'], ['IRDB', 198.01, 'them'], ['ClickHouse', 74.82, 'them'], ['PostgreSQL', 48.38, 'them']], '2.85\u00d7'],
        ['Mix, 1M rows, 8 clients', [['RamSQL', 1260.67, 'us'], ['DuckDB', 337.89, 'them'], ['IRDB', 304.12, 'them'], ['ClickHouse', 110.88, 'them'], ['PostgreSQL', 102.40, 'them']], '3.73\u00d7'],
        ['48 clients on 4 vCPUs', [['RamSQL', 1313.79, 'us'], ['DuckDB', 338.37, 'them'], ['IRDB', 322.83, 'them'], ['ClickHouse', 106.14, 'them'], ['PostgreSQL', 93.00, 'them']], '3.88\u00d7'],
        ['Skewed data, 8 clients', [['RamSQL', 1237.23, 'us'], ['DuckDB', 317.39, 'them'], ['IRDB', 293.41, 'them'], ['ClickHouse', 88.65, 'them'], ['PostgreSQL', 66.08, 'them']], '3.90\u00d7'],
        ['4M rows, 8 clients', [['RamSQL', 256.58, 'us'], ['IRDB', 105.93, 'them'], ['DuckDB', 75.44, 'them'], ['ClickHouse', 29.36, 'them'], ['PostgreSQL', 17.88, 'them']], '2.42\u00d7']
      ]
    },
    bi: {
      scale: 'log',
      href: 'https://github.com/benor1470/dbMeter/actions/runs/52402989849',
      note: 'RamSQL 0.5.2 on the reviewers’ BI queries, 8 clients, every result checked. IRDB result cache on. Full mix: two trials, RamSQL’s slowest against each rival’s fastest. Log scale.',
      rows: [
        ['Full 19-query BI mix', [['RamSQL', 1656.56, 'us'], ['IRDB', 65.11, 'them'], ['PostgreSQL', 2.49, 'them']], '25.4\u00d7'],
        ['Sales mix, 1M rows', [['RamSQL', 4938.07, 'us'], ['IRDB', 344.11, 'them'], ['PostgreSQL', 5.67, 'them']], '14.4\u00d7'],
        ['Sales mix, 5M rows', [['RamSQL', 579.84, 'us'], ['IRDB', 94.24, 'them'], ['PostgreSQL', 1.52, 'them']], '6.2\u00d7']
      ]
    },
    scale: {
      scale: 'log',
      href: 'https://github.com/benor1470/dbMeter/actions/runs/52402989849',
      note: 'RamSQL 0.5.2, 1M rows, 8 JDBC clients, every result checked. Log scale.',
      rows: [
        ['Primary-key lookup', [['RamSQL', 858837.47, 'us'], ['PostgreSQL', 122162.33, 'them'], ['IRDB', 1156.65, 'them']], '7.0\u00d7'],
        ['Filtered scan', [['RamSQL', 3961.75, 'us'], ['IRDB', 679.00, 'them'], ['PostgreSQL', 81.00, 'them']], '5.8\u00d7'],
        ['Top-N sort', [['RamSQL', 2511.22, 'us'], ['IRDB', 38.77, 'them'], ['PostgreSQL', 34.81, 'them']], '65\u00d7']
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
    ['<span class="m">$</span> ramsql --machine-capacity --memory \\\n    --table-rows 1000000,131072,... --work-rows 262144 \\\n    --max-clients 56 --workers 4 ...\n', 1],
    ['<span class="m">{ ...excerpt</span>\n  <span class="k">"available_physical"</span>: <span class="s">15281221632</span>,\n  <span class="k">"process_budget_bytes"</span>: <span class="s">14253408512</span>,\n  <span class="k">"backing_bytes"</span>: <span class="s">456172064</span>,\n  <span class="k">"query_workspace_bytes"</span>: <span class="s">1019215872</span>,\n  <span class="k">"client_metadata_bytes"</span>: <span class="s">87556672</span>,\n  <span class="k">"startup_region_bytes"</span>: <span class="s">1630388224</span>,\n  <span class="k">"startup_fits"</span>: <span class="t">true</span>,\n  <span class="k">"pressure"</span>: <span class="t">false</span>,\n  <span class="k">"read_workers"</span>: <span class="s">4</span>\n<span class="m">}</span>\n\n', 0],
    ['<span class="m"># 1.6 GB charged at startup, inside a 14.3 GB budget it never exceeds.</span>\n<span class="m">$</span> <span class="caret"></span>', 0]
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
