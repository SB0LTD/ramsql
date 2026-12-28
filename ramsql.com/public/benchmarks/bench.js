'use strict';

// ramsql.com/benchmarks: data/index.json lists the suites copied from dbMeter's benchmark-results branch
// by ramsql.com/tools/update_benchmarks.py.
// Each number belongs to the binary it measured (ramsql_version in each summary).
const ENGINES = [['ramsql', 'RamSQL'], ['postgres', 'PostgreSQL'], ['irdb', 'IRDB'], ['irdb-nocache', 'IRDB, no subquery cache'],
  ['duckdb', 'DuckDB'], ['clickhouse', 'ClickHouse']];
const SHORT = { ramsql: 'RamSQL', postgres: 'PostgreSQL', irdb: 'IRDB', 'irdb-nocache': 'IRDB no cache', duckdb: 'DuckDB', clickhouse: 'ClickHouse' };
const $ = id => document.getElementById(id);
const number = (value, decimals = 0) => Number.isFinite(value)
  ? new Intl.NumberFormat('en', { maximumFractionDigits: decimals, minimumFractionDigits: decimals }).format(value) : '—';

function element(tag, content, className) {
  const item = document.createElement(tag);
  if (content !== undefined) item.textContent = content;
  if (className) item.className = className;
  return item;
}

function cell(content, className) {
  const td = element('td', undefined, className);
  if (content instanceof Node) td.append(content); else td.textContent = content;
  return td;
}

function table(head, rows, numericFrom = 1) {
  const wrap = element('div', undefined, 'scroll-x');
  const grid = element('table');
  const top = element('tr');
  top.append(...head.map((text, index) => element('th', text, index >= numericFrom ? 'num' : '')));
  const thead = element('thead');
  thead.append(top);
  const tbody = element('tbody');
  tbody.append(...rows.map(cells => {
    const row = element('tr');
    row.append(...cells.map((content, index) => cell(content, index >= numericFrom ? 'num' : '')));
    return row;
  }));
  grid.append(thead, tbody);
  wrap.append(grid);
  return wrap;
}

function ratio(value) {
  return element('strong', value === undefined ? '—' : `${number(value, 2)}×`, value >= 2 ? 'win' : 'loss');
}

// The fastest other engine, whichever setup it ran in (IRDB runs in two).
function fastest(row) {
  return Object.keys(row.engines).filter(key => key !== 'ramsql')
    .sort((x, y) => row.engines[y].median_qps - row.engines[x].median_qps)[0];
}

function lead(row) {
  const reference = fastest(row);
  return reference && row.engines.ramsql ? row.engines.ramsql.median_qps / row.engines[reference].median_qps : undefined;
}

// p99 of RamSQL and of the engine the ratio uses.
function p99(row) {
  const reference = fastest(row);
  const ram = row.engines.ramsql ? number(row.engines.ramsql.median_p99_ms, 1) : '-';
  return reference ? `${ram} · ${number(row.engines[reference].median_p99_ms, 1)} (${SHORT[reference]})` : ram;
}

function suite(summary) {
  const shown = ENGINES.filter(([key]) => !(summary.not_applicable || {})[key]);
  const panel = element('section', undefined, 'panel suite');
  panel.id = summary.suite;
  const head = element('div', undefined, 'suite-head');
  const title = element('div');
  title.append(element('span', summary.valid ? 'Valid evidence' : 'Invalid or incomplete', summary.valid ? 'badge ok' : 'badge bad'),
    element('h2', summary.suite_title || summary.suite));
  const facts = [summary.ramsql_version ? `RamSQL ${summary.ramsql_version} binary` : '',
    summary.sales_rows ? `${number(summary.sales_rows)} sales rows${summary.skew ? ', skewed' : ''}` : '',
    `${summary.policy.trials} × ${summary.policy.duration} s trials`, `${number(summary.pool)} fresh parameter rows per template`,
    summary.ramsql_storage ? `RamSQL ${summary.ramsql_storage} storage` : ''].filter(Boolean);
  title.append(element('p', facts.join(' · ')));
  head.append(title);
  if (summary.run_url) {
    const link = element('a', 'CI evidence ↗', 'btn btn-ghost evidence');
    link.href = summary.run_url;
    head.append(link);
  }
  panel.append(head);
  panel.append(table(['Queries/s, clients', ...shown.map(([key]) => SHORT[key]), 'Ratio', 'p99 ms, RamSQL · fastest'],
    summary.rows.map(row => [String(row.clients),
      ...shown.map(([key]) => row.engines[key] ? number(row.engines[key].median_qps, 1) : 'not scored'),
      ratio(lead(row)),
      p99(row)])));
  const writes = summary.rows.flatMap(row => shown.filter(([key]) => row.engines[key] && row.engines[key].writes_tps !== undefined)
    .map(([key, name]) => [String(row.clients), name, number(row.engines[key].writes_tps, 1), number(row.engines[key].writes_p99_ms, 1)]));
  if (writes.length) {
    panel.append(element('h3', `Writes during the reads (${summary.writers} writer clients, 2 statements per update)`));
    panel.append(table(['Readers', 'Engine', 'Updates/s', 'Update p99 ms'], writes, 2));
  }
  const last = summary.rows[summary.rows.length - 1];
  if (last && Object.keys(last.engines).length) {
    const details = element('details');
    details.append(element('summary', `Per template at ${last.clients} client${last.clients === 1 ? '' : 's'} (median q/s)`));
    details.append(table(['Template', ...shown.map(([key]) => SHORT[key])], summary.templates.map(name =>
      [name, ...shown.map(([key]) => last.engines[key] ? number(last.engines[key].templates[name], 1) : '-')])));
    panel.append(details);
  }
  const absent = Object.entries(summary.not_applicable || {}).filter(([key]) => SHORT[key] && key !== 'irdb-nocache');
  if (absent.length) panel.append(element('p', `Not in this test: ${absent.map(([, reason]) => reason).join('. ')}.`, 'small'));
  for (const [list, heading] of [[summary.notes || summary.reference_notes, 'Wrong answers from a reference engine (disclosed)'], [summary.issues, 'Issues']]) {
    if (list && list.length) {
      panel.append(element('h3', heading));
      const ul = element('ul');
      ul.append(...list.map(text => element('li', text)));
      panel.append(ul);
    }
  }
  const reused = Object.entries(summary.sources || {}).filter(([, source]) => source);
  if (reused.length) {
    const p = element('p', 'Reused reference results from earlier runs: ', 'small');
    reused.forEach(([engine, source], index) => {
      const link = element('a', `${SHORT[engine] || engine}`);
      link.href = source.run_url;
      p.append(index ? ', ' : '', link);
    });
    panel.append(p);
  }
  return panel;
}

async function load() {
  try {
    const index = await (await fetch('/benchmarks/data/index.json', { cache: 'no-cache' })).json();
    const summaries = await Promise.all(index.suites.map(async name => (await fetch(`/benchmarks/data/${name}.json`, { cache: 'no-cache' })).json()));
    const versions = [...new Set(summaries.map(summary => summary.ramsql_version).filter(Boolean))];
    const measured = versions.length ? `Measured on RamSQL ${versions.join(', ')}` : 'RamSQL version not recorded';
    $('as-of').textContent = `${measured} · Updated ${index.published} · dbMeter benchmark-results ${index.results_commit.slice(0, 8)}`;
    $('tiles').replaceChildren(...summaries.flatMap(summary => summary.rows.filter(row => lead(row) !== undefined).map(row => {
      const tile = element('a', undefined, 'tile');
      tile.href = `#${summary.suite}`;
      tile.append(element('span', `${summary.writers ? 'reads during writes' : summary.suite} · ${row.clients} client${row.clients === 1 ? '' : 's'}`), ratio(lead(row)));
      return tile;
    })));
    $('suites').replaceChildren(...summaries.map(suite));
  } catch (error) {
    $('suites').replaceChildren(element('p', `Could not load the results: ${error.message}`, 'loading'));
  }
}

load();
