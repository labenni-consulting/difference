    const TAB_PATHS = {
      overview: '/ci/overview',
      diff: '/ci/diff',
      stats: '/ci/stats',
      parity: '/ci/parity',
      lineage: '/ci/lineage',
      columns: '/ci/columns',
      test: '/ci/test',
    };
    const PATH_TABS = Object.fromEntries(
      Object.entries(TAB_PATHS).map(([tab, path]) => [path, tab])
    );

    const data = JSON.parse(document.getElementById('ci-impact-data').textContent);
    const modified = new Set(data.modified || []);
    const impact = new Set(data.impact_models || []);
    const dag = new Set(data.dag_models || []);
    const pr = String(data.pr_number || '');
    const DOCGLOW_LIVE = /^\d+$/.test(pr);  // a docglow preview only exists for numbered PRs

    // Under /ci/* a tab is a path (the SWA deploy and the local demo); anywhere else (the 8760 index serves the page as one file) it is ?tab=.
    const ON_CI_PATH = /^\/ci(\/|$)/.test(location.pathname);
    function tabUrl(tab, hash) {
      const h = hash ? '#' + hash : '';
      if (ON_CI_PATH) return TAB_PATHS[tab] + prQuery() + h;
      const q = new URLSearchParams(location.search);
      q.set('tab', tab);
      return location.pathname + '?' + q.toString() + h;
    }

    function prQuery() {
      return pr ? '?pr=' + encodeURIComponent(pr) : '';
    }

    function canonicalizePath() {
      const path = location.pathname.replace(/\/index\.html$/, '').replace(/\/$/, '') || '/ci';
      if (path === '/ci' || path.endsWith('/ci/index.html')) {
        location.replace(TAB_PATHS.overview + prQuery());
        return null;
      }
      return path;
    }

    function tabFromPath(path) {
      return PATH_TABS[path] || new URLSearchParams(location.search).get('tab') || 'overview';
    }

    const FOLDED = { stats: 'diff', parity: 'diff', columns: 'diff' };  // old tabs now live inside Data diff

    function activateTab(requested) {
      const tab = FOLDED[requested] || requested;
      document.querySelectorAll('nav.tabs a').forEach(a => {
        a.classList.toggle('active', a.dataset.tab === tab);
      });
      document.querySelectorAll('section.panel').forEach(p => {
        p.classList.toggle('active', p.id === tab);
      });
      document.title = 'CI impact — PR ' + pr + ' — ' + tab;
      const sec = requested === 'columns' ? document.getElementById('columns') : null;
      if (sec) { sec.open = true; setTimeout(() => sec.scrollIntoView(), 150); }
    }

    function esc(s) {
      return String(s == null ? '' : s)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
    }

    function modelRole(name) {
      if (modified.has(name)) return 'modified';
      if (!modified.size && ((data.modified_tests || []).length || (data.removed_tests || []).length)) return 'read by changed tests';
      return 'downstream';
    }

    function shortModel(name) {
      return name.length > 28 ? name.slice(0, 26) + '…' : name;
    }

    function renderKpiRow(el, items) {
      el.innerHTML = items.map(it => (
        '<div class="kpi"><div class="val">' + it.val + '</div><div class="lbl">' + it.lbl + '</div></div>'
      )).join('');
    }


    // ── Shared by sidebar, Overview and Data diff ────────────────────────
    const fmtN = n => (n === null || n === undefined) ? '—' : Number(n).toLocaleString('en-US');
    const ddData = data.datadiff || {};
    const ddBy = Object.fromEntries((ddData.models || []).map(m => [m.model, m]));
    const ddSkipBy = Object.fromEntries((ddData.skipped || []).map(x => [x.model, x]));
    const sampleK = m => (m && m.sampled && m.sampled.keep_one_in) || 1;
    // Row-matched models count a changed row as one removed plus one added, so the larger side is the row count.
    const ddRows = m => (m.matched_by === 'row' ? Math.max(m.rows_added || 0, m.rows_removed || 0) : (m.rows_changed || 0) + (m.rows_added || 0) + (m.rows_removed || 0)) * sampleK(m);
    function ddBar(m, mini) {
      const parts = [['same', m.rows_same], ['changed', m.rows_changed], ['added', m.rows_added], ['removed', m.rows_removed]];
      const total = parts.reduce((sum, p) => sum + (p[1] || 0), 0);
      return '<div class="ddbar' + (mini ? ' mini' : '') + '">' + (total ? parts.map(p => p[1] ?
        '<span class="dd-' + p[0] + '" title="' + p[0] + ' ' + fmtN(p[1]) + '" style="width:' + Math.max(0.6, 100 * p[1] / total).toFixed(2) + '%"></span>' : '').join('') : '') + '</div>';
    }
    // What the data diff says about one model: a css class and a short label.
    function modelState(n) {
      const d = ddBy[n];
      if (d) {
        if (d.status === 'error') return { cls: 'error', label: 'not built' };
        if (d.status === 'new') return { cls: 'new', label: 'new' };
        if (d.status === 'identical') return { cls: 'identical', label: 'identical' };
        const rows = ddRows(d);
        // Differs, but none of its changed parents passed a change on: partial CI data, not the PR.
        if (d.cause === 'not_pr') return { cls: 'noise', label: (rows ? (sampleK(d) > 1 ? '≈' : '') + fmtN(rows) + ' rows' : 'differs') + ' · not from this PR' };
        if (d.status === 'no_key' && !rows) return { cls: 'changed', label: 'no key' };
        if (rows) return { cls: 'changed', label: (sampleK(d) > 1 ? '≈' : '') + fmtN(rows) + ' rows' };
        // No row differs: say which schema change it was, so "0 rows" does not read as "nothing happened".
        const cols = d.columns || [], nAdd = cols.filter(c => c.status === 'added').length, nRem = cols.filter(c => c.status === 'removed').length;
        const typed = cols.some(c => c.status === 'changed');
        const bits = [nAdd ? (nAdd > 1 ? nAdd + ' new columns' : 'new column') : '', nRem ? (nRem > 1 ? nRem + ' dropped columns' : 'dropped column') : ''].filter(Boolean);
        return { cls: 'changed', label: bits.length && !typed ? bits.join(', ') + ', rows equal' : 'schema change' };
      }
      const sk = ddSkipBy[n];
      if (sk) {
        const po = sk.parent_prod_only || [];
        return { cls: 'skipped', label: sk.reason === 'not modified' ? 'not edited' : /added columns/.test(sk.reason || '') ? 'new columns unused' : 'parents identical',
          note: po.length ? po.join(', ') + ' changed in this PR and has rows that exist only in prod; if the PR deletes rows, this model was not checked for it.' : '' };
      }
      return { cls: 'unknown', label: ddData.enabled ? 'not compared' : 'no data diff' };
    }
    // Opening a model (sidebar, Overview, Lineage) switches to the Data diff tab without a page load.
    document.addEventListener('click', e => {
      const a = e.target.closest('[data-open]');
      if (!a || e.metaKey || e.ctrlKey || !window.ciOpenModel) return;
      e.preventDefault();
      window.ciOpenModel(a.dataset.open);
    });

    // Sidebar: every model of the PR with a status dot.
    (function () {
      const el = document.getElementById('diff-tree');
      const names = new Set([...(data.modified || []), ...(data.impact_models || []), ...Object.keys(ddBy)]);
      const walk = Object.keys(ddBy);  // data-diff order: edited models first, then what they feed
      const list = [...walk, ...[...names].filter(n => !ddBy[n]).sort((a, b) => (modified.has(b) - modified.has(a)) || a.localeCompare(b))];
      const link = !!ddData.enabled;
      // Lineage inside a group: each model's nearest ancestors in the same group, found through models of other groups.
      const parentsOf = {};
      (data.model_edges || []).forEach(e => (parentsOf[e.to] = parentsOf[e.to] || []).push(e.from));
      function groupTree(ns) {
        const inGroup = new Set(ns), pos = Object.fromEntries(ns.map((n, i) => [n, i]));
        const up = {}, depth = {};
        ns.forEach(n => {
          const found = new Map(), seen = new Set([n]);
          let frontier = (parentsOf[n] || []).map(p => [p, 0]);
          while (frontier.length) {
            const next = [];
            frontier.forEach(([p, hops]) => {
              if (seen.has(p)) return;
              seen.add(p);
              if (inGroup.has(p)) { if (!found.has(p)) found.set(p, hops); }
              else (parentsOf[p] || []).forEach(q => next.push([q, hops + 1]));
            });
            frontier = next;
          }
          up[n] = [...found].sort((a, b) => pos[a[0]] - pos[b[0]]);
        });
        const depthOf = (n, stack = new Set()) => {
          if (depth[n] !== undefined) return depth[n];
          if (stack.has(n)) return 0;
          stack.add(n);
          return (depth[n] = up[n].length ? 1 + Math.max(...up[n].map(([p]) => depthOf(p, stack))) : 0);
        };
        ns.forEach(n => depthOf(n));
        // Name only the closest ancestors: drop one that is already an ancestor of another listed one.
        const anc = {};
        const ancOf = (n, stack = new Set()) => {
          if (anc[n]) return anc[n];
          if (stack.has(n)) return new Set();
          stack.add(n);
          return (anc[n] = new Set(up[n].flatMap(([p]) => [p, ...ancOf(p, stack)])));
        };
        ns.forEach(n => ancOf(n));
        ns.forEach(n => { up[n] = up[n].filter(([p]) => !up[n].some(([q]) => q !== p && anc[q] && anc[q].has(p))); });
        // List a model right after the last of its in-group parents, so every parent is above it.
        const kids = {}, roots = [];
        ns.forEach(n => up[n].length ? up[n].forEach(([p]) => (kids[p] = kids[p] || []).push(n)) : roots.push(n));
        const out = [], placed = new Set();
        const visit = n => {
          if (placed.has(n) || !up[n].every(([p]) => placed.has(p))) return;
          placed.add(n); out.push(n); (kids[n] || []).forEach(visit);
        };
        roots.forEach(visit);
        ns.forEach(n => { if (!placed.has(n)) { placed.add(n); out.push(n); (kids[n] || []).forEach(visit); } });
        return out.map(n => ({ n, depth: depth[n], up: up[n], hasKids: !!(kids[n] || []).length }));
      }
      const relation = t => {
        if (!t.up.length) return t.hasKids ? 'parent' : '';
        // Each parent with its own distance: models outside the list between it and this one.
        return 'child of ' + t.up.map(([p, h]) => p + (h ? ' (via ' + h + (h === 1 ? ' model' : ' models') + ')' : '')).join(', ');
      };
      const node = (n, t) => {
        const st = modelState(n);
        const rel = t ? relation(t) : '';
        const inner = '<i class="dot ' + st.cls + '"></i><span><code>' + esc(n).replace(/_/g, '_<wbr>') + '</code><small>' + (ddBy[n] && ddBy[n].dup_keys ? '⚠ ' : '') + esc(st.label) + (modified.has(n) ? ' · edited' : '') + '</small>' +
          (rel ? '<small class="side-rel" data-testid="side-rel">' + esc(rel).replace(/_/g, '_<wbr>') + '</small>' : '') + '</span>';
        const attrs = ' data-depth="' + (t ? Math.min(t.depth, 3) : 0) + '"';
        return link ? '<a class="sidenode"' + attrs + ' href="' + tabUrl('diff', encodeURIComponent(n)) + '" data-open="' + esc(n) + '">' + inner + '</a>'
          : '<div class="sidenode"' + attrs + '>' + inner + '</div>';
      };
      // Three groups by what the data diff found; models it did not compare get a fourth only when there are any.
      const groupOf = n => ({ changed: 'changed', new: 'changed', noise: 'not from this PR', error: 'not built', identical: 'identical', skipped: 'identical' }[modelState(n).cls] || 'not compared');
      // Models the PR deletes or switches off: no table on the CI side, so no data diff to open.
      const gone = data.removed_models || [];
      const goneNode = r => '<div class="sidenode" data-removed="' + esc(r.name) + '"><i class="dot removed"></i><span><code>' + esc(r.name).replace(/_/g, '_<wbr>') +
        '</code><small>' + (r.now_disabled ? 'switched off' : r.was_disabled ? 'deleted · was already switched off' : 'deleted') + '</small></span></div>';
      const goneHtml = gone.length ? '<div class="side-group" data-group="removed"><span>removed</span><b>' + gone.length + '</b></div>' + gone.map(goneNode).join('') : '';
      el.innerHTML = (['changed', 'not from this PR', 'identical', 'not built', 'not compared'].map(g => {
        const ns = list.filter(n => groupOf(n) === g);
        return ns.length ? '<div class="side-group" data-group="' + g + '"><span>' + g + '</span><b>' + ns.length + '</b></div>' + groupTree(ns).map(t => node(t.n, t)).join('') : '';
      }).join('') + goneHtml) || '<p class="muted" style="padding:0 0.7rem">No models.</p>';
    })();
    window.ciMarkSelected = name => document.querySelectorAll('#diff-tree .sidenode').forEach(a => a.classList.toggle('sel', a.dataset.open === name));

    const rowStats = data.row_stats || [];

    // Schema changes (added/removed columns) across modified models.
    const changedModels = (data.models || []).filter(m => m.modified && m.column_changes);
    const colsAdded = changedModels.reduce((s, m) => s + (m.column_changes.added || []).length, 0);
    const colsRemoved = changedModels.reduce((s, m) => s + (m.column_changes.removed || []).length, 0);
    const newModels = changedModels.filter(m => m.column_changes.new_model).length;

    const testInfo = data.tests || { total: 0, have_status: false };
    const testKpi = testInfo.have_status
      ? { val: testInfo.failed ? '<span class="fail-text">' + testInfo.failed + ' failed</span>' : (testInfo.passed ?? 0) + '/' + testInfo.total,
          lbl: testInfo.failed ? 'checks' : 'checks passing' + (testInfo.warn || testInfo.not_run ? ' · ' + [testInfo.warn ? testInfo.warn + ' warn' : '', testInfo.not_run ? testInfo.not_run + ' not run' : ''].filter(Boolean).join(', ') : '') }
      : { val: testInfo.total || '—', lbl: 'checks covering' };

    const ddModels = ddData.models || [];
    const modelNames = [...new Set([...(data.modified || []), ...(data.impact_models || []), ...ddModels.map(m => m.model)])];
    const changedN = modelNames.filter(n => modelState(n).cls === 'changed').length;
    const diffRowsTotal = ddModels.filter(m => m.cause !== 'not_pr').reduce((sum, m) => sum + ddRows(m), 0);
    const colCount = st => ddModels.filter(m => m.cause !== 'not_pr').reduce((sum, m) => sum + (m.columns || []).filter(c => c.status === st).length, 0);
    const colAdd = ddData.enabled ? colCount('added') : colsAdded, colRem = ddData.enabled ? colCount('removed') : colsRemoved, colChg = colCount('changed');
    renderKpiRow(document.getElementById('overview-kpis'), [
      { val: changedN + ' / ' + modelNames.length, lbl: 'models changed by this PR' + (ddModels.some(m => m.cause === 'not_pr') ? ' (' + ddModels.filter(m => m.cause === 'not_pr').length + (ddData.partial ? ' more differ from partial CI data)' : ' more differ, not from this PR)') : '') },
      { val: ddData.enabled ? (ddModels.some(m => sampleK(m) > 1) ? '≈' : '') + fmtN(diffRowsTotal) : '—', lbl: 'rows differ' },
      { val: '<span class="cc-add">+' + colAdd + '</span> <span class="cc-rem">−' + colRem + '</span> <span class="cc-chg">~' + colChg + '</span>', lbl: 'columns added / dropped / changed' },
      { val: (data.exposures || []).length, lbl: 'dbt exposures' + ((data.modified || []).some(n => n.startsWith('exp_')) ? ' (export feeds are not tracked)' : '') },
      testKpi,
    ]);

    function diffHtml(diff) {
      return '<pre class="diff">' + diff.split('\n').map(line => {
        const cls = line.startsWith('+') && !line.startsWith('+++') ? 'add'
          : (line.startsWith('-') && !line.startsWith('---') ? 'del'
          : (line.startsWith('@@') || line.startsWith('diff ') || line.startsWith('index ') || line.startsWith('+++') || line.startsWith('---') ? 'hd' : ''));
        return cls ? '<span class="' + cls + '">' + esc(line) + '</span>' : esc(line);
      }).join('\n') + '</pre>';
    }
    function buildBadge(b) {
      if (!b || !b.status) return '';
      const ok = b.status === 'success';
      const t = b.execution_time != null ? ' ' + Number(b.execution_time).toFixed(1) + 's' : '';
      return ' <span class="badge ' + (ok ? '' : 'badge-del') + '">build: ' + esc(b.status) + t + '</span>';
    }

    // What changed — per modified model: added/removed columns, build status, SQL diff.
    const whatChangedRoot = document.getElementById('what-changed-root');
    if (!changedModels.length) {
      whatChangedRoot.innerHTML = '<p class="muted">No column-level schema changes detected from the manifest diff.</p>';
    } else {
      whatChangedRoot.innerHTML = changedModels.map(m => {
        const cc = m.column_changes;
        const tag = cc.new_model ? ' <span class="badge">new model</span>' : '';
        const added = (cc.added || []).map(c => '<code>' + c + '</code>').join(', ');
        const removed = (cc.removed || []).map(c => '<code>' + c + '</code>').join(', ');
        let rows = '';
        if (added) rows += '<div><span class="badge badge-add">+ added</span> ' + added + '</div>';
        if (removed) rows += '<div><span class="badge badge-del">− removed</span> ' + removed + '</div>';
        if (!rows) rows = '<div class="muted">SQL logic changed; no column add/remove — see the diff below.</div>';
        if (m.sql_diff) {
          rows += '<details><summary class="muted">SQL diff (vs main)</summary>' + diffHtml(m.sql_diff) + '</details>';
        }
        return '<div class="change-block"><code><strong>' + m.name + '</strong></code>' + tag + buildBadge(m.build) + rows + '</div>';
      }).join('');
    }

    // Checks — coverage always; pass/fail + failure detail when slim-CI reported it.
    const testsRoot = document.getElementById('tests-root');
    let testsHtml = '';
    const untested = data.untested_new_columns || [];
    if (untested.length) {
      const cols = untested.map(u => u.columns.map(c => '<code>' + u.model + '.' + c + '</code>').join(', ')).join(', ');
      testsHtml += '<p class="fail-text"><span class="badge badge-del">no check</span> New column(s) added without a check: ' + cols + '</p>' + untestedYaml();
    }
    if (!testInfo.total) {
      testsHtml += '<p class="muted">No dbt checks guard the changed models in this closure.</p>';
    } else {
      testsHtml += testInfo.have_status
        ? ('<p class="' + (testInfo.failed ? 'fail-text' : '') + '" data-testid="tests-buckets"><strong>' + (testInfo.passed ?? 0) + ' passed' + (testInfo.failed ? ', ' + testInfo.failed + ' failed' : '') + '</strong> of ' + testInfo.total + ' checks in slim-CI' +
          (testInfo.warn ? ' · ' + testInfo.warn + ' warn <span class="muted">(reported, not failing)</span>' : '') +
          (testInfo.partial_only ? ' · ' + testInfo.partial_only + ' row-count / recency <span class="muted">(cannot pass on a partial CI build)</span>' : '') +
          (testInfo.not_run ? ' · ' + testInfo.not_run + ' not run <span class="muted">(no result in this build)</span>' : '') +
          '. <span class="muted">Whether a check fails on main too is not in this report.</span></p>')
        : '<p class="muted">' + testInfo.total + ' checks cover these models. Run status not captured in this payload (manifest coverage only).</p>';
      testsHtml += '<table><thead><tr><th>check</th><th>model</th><th>status</th><th>detail</th></tr></thead><tbody>';
      const bucketOrder = { failed: 0, warn: 1, partial_only: 2, not_run: 3, passed: 4 };
      const bucketLabel = { failed: 'failed', warn: 'warn', partial_only: 'partial build', not_run: 'not run', passed: 'pass' };
      [...(testInfo.tests || [])].sort((a, b) => (bucketOrder[a.bucket] ?? 4) - (bucketOrder[b.bucket] ?? 4)).forEach(t => {
        const failed = t.bucket ? t.bucket === 'failed' : ['fail', 'error'].includes(t.status);
        const st = t.status || t.bucket
          ? '<span class="' + (failed ? 'fail-text' : t.bucket === 'warn' ? 'c-chg' : 'muted') + '" title="' + esc(t.status || '') + '">' + esc(t.bucket ? bucketLabel[t.bucket] : t.status) + '</span>'
          : '<span class="muted">covered</span>';
        const detail = t.failures != null && t.failures !== 0
          ? '<span class="fail-text">' + t.failures + ' failing row(s)</span>'
          : (t.message ? '<span class="muted">' + esc(t.message) + '</span>' : '');
        testsHtml += '<tr><td><code>' + esc(t.name) + '</code></td><td>' + (t.models || []).map(x => '<code>' + x + '</code>').join(', ') + '</td><td>' + st + '</td><td>' + detail + '</td></tr>';
      });
      testsHtml += '</tbody></table>';
    }
    testsRoot.innerHTML = testsHtml;
    document.getElementById('tests-sum').textContent = '— ' + (testInfo.have_status ? (testInfo.failed ? testInfo.failed + ' failed · ' : '') + (testInfo.passed ?? 0) + ' of ' + testInfo.total + ' passing' : (testInfo.total || 0) + ' covering');

    // Verdict: the risk level with one line per point to review.
    const risk = data.risk || { level: 'low', reasons: [] };
    const riskBanner = document.getElementById('risk-banner');
    if (riskBanner) {
      const riskIcons = (data.labels && data.labels.risk_icons) || { high: '🔴', medium: '🟡', low: '🟢' };
      const points = (risk.reasons || []).map(r => ({ tone: /breaking|failed|removed/i.test(r) ? 'red' : 'amber', text: r }));
      ddModels.filter(m => m.status === 'error').forEach(m => points.push({ tone: 'red', text: m.model + ' could not be compared — no built table' }));
      const head = points.length ? 'Review needed — ' + points.length + ' point' + (points.length === 1 ? '' : 's') : 'Nothing to review';
      riskBanner.innerHTML = '<div class="verdict risk-' + risk.level + '" data-testid="verdict">'
        + '<div class="vhead">' + (riskIcons[risk.level] || '') + ' <span class="risk-level">' + risk.level + ' risk</span>' + head + '</div>'
        + '<ul>' + points.map(p => '<li><span class="chip ' + p.tone + '">' + (p.tone === 'red' ? 'blocking' : 'check') + '</span><span>' + esc(p.text) + '</span></li>').join('') + '</ul></div>';
    }

    // A schema.yml stub for new columns without a check; accepted values come from the build when known.
    function untestedYaml() {
      const un = data.untested_new_columns || [];
      if (!un.length) return '';
      const colOf = (m, c) => ((ddBy[m] || {}).columns || []).find(x => x.name === c) || {};
      const vals = (m, c) => (colOf(m, c).values || []).filter(v => v.value !== null).map(v => v.value);
      // Only what the report proves: the list is complete when the profile counts no more distinct values than are listed,
      // and a column has no NULLs when the profile counted none. Anything else is left as a comment to check.
      const checks = (m, c) => {
        const col = colOf(m, c), prof = (col.profile || {}).ci || {}, v = vals(m, c), out = [], todo = [];
        if (prof.nulls === 0) out.push('          - not_null'); else todo.push('          # check: not_null (the report does not show 0 NULLs)');
        const q = x => "'" + String(x).replace(/'/g, "''") + "'";
        if (v.length && typeof prof.distinct === 'number' && prof.distinct <= v.length) out.push('          - accepted_values:\n              values: [' + v.map(q).join(', ') + ']');
        else if (v.length) todo.push('          # check: accepted_values (the report lists only the top ' + v.length + ' values, not all): [' + v.map(x => String(x).replace(/\s+/g, ' ')).join(', ') + ']');
        return (out.length ? '\n' + out.join('\n') : ' []') + (todo.length ? '\n' + todo.join('\n') : '');
      };
      const yaml = un.map(u => 'models:\n  - name: ' + u.model + '\n    columns:\n' + u.columns.map(c =>
        '      - name: ' + c + '\n        data_tests:' + checks(u.model, c)
      ).join('\n')).join('\n');
      const noVals = un.some(u => u.columns.some(c => !vals(u.model, c).length));
      return '<details class="ddsame" data-testid="untested-yaml" open><summary>Suggested checks — paste into the model\'s yml</summary><pre class="diff">' + esc(yaml) + '</pre>' +
        (noVals ? '<p class="muted ddnote">Values seen in the build are not in this report yet; add <code>accepted_values</code> once you know them.</p>' : '') + '</details>';
    }

    // What this PR does: one line per edited model, then what happened downstream and how complete the comparison is.
    (function () {
      const card = document.getElementById('pr-does-card'), el = document.getElementById('pr-does-root');
      if (!card || !el) return;
      const edited = (data.modified || []).filter(n => ddBy[n] || ddSkipBy[n]);
      if (!ddData.enabled || !edited.length) return;
      const est = (m, v) => (sampleK(m) > 1 ? '≈' : '') + fmtN(v * sampleK(m));
      const line = n => {
        const d = ddBy[n];
        if (!d) return '<li><code>' + esc(n) + '</code> — not compared (' + esc((ddSkipBy[n] || {}).reason || 'skipped') + ')</li>';
        const cols = d.columns || [], c = k => cols.filter(x => x.status === k);
        const both = (d.rows_same || 0) + (d.rows_changed || 0);
        let what;
        if (d.status === 'new') what = 'new model, ' + fmtN(d.rows_ci) + ' rows';
        else if (d.status === 'error') what = '<span class="fail-text">not built</span>';
        else if (d.status === 'identical') what = 'edited, data identical on ' + est(d, both) + ' rows';
        else {
          const bits = [];
          if (c('added').length) bits.push('+' + c('added').length + ' new column' + (c('added').length > 1 ? 's' : '') + ' ' + c('added').map(x => '<code>' + esc(x.name) + '</code>').join(', '));
          if (c('removed').length) bits.push('−' + c('removed').length + ' dropped ' + c('removed').map(x => '<code>' + esc(x.name) + '</code>').join(', '));
          if (d.rows_changed) bits.push('<span class="c-chg">' + est(d, d.rows_changed) + ' rows changed</span> in ' + c('changed').length + ' column' + (c('changed').length === 1 ? '' : 's'));
          if (d.rows_added) bits.push('<span class="c-add">+' + est(d, d.rows_added) + ' rows</span>');
          if (d.rows_removed) bits.push('<span class="c-rem">−' + est(d, d.rows_removed) + ' rows</span>');
          if (!d.rows_changed && !d.rows_added && !d.rows_removed) {
            const typed = c('changed');
            bits.push(typed.length ? 'type changed on ' + typed.map(x => '<code>' + esc(x.name) + '</code>').join(', ') + ', values equal on ' + est(d, both) + ' rows'
              : 'every other column equal on ' + est(d, both) + ' rows');
          }
          what = bits.join(' · ');
        }
        return '<li><a href="' + tabUrl('diff', encodeURIComponent(n)) + '" data-open="' + esc(n) + '"><code>' + esc(n) + '</code></a> — ' + what + '</li>';
      };
      const down = ddModels.filter(m => m.origin === 'inherited');
      const byPr = down.filter(m => m.cause !== 'not_pr' && m.status !== 'identical'), noise = down.filter(m => m.cause === 'not_pr');
      const same = down.filter(m => m.status === 'identical').length + (ddData.skipped || []).filter(x => x.reason !== 'not modified').length;
      const downTxt = 'Downstream: <b>' + byPr.length + '</b> changed because of it' + (noise.length ? ' · <b>' + noise.length + '</b> differ only from the partial CI data <span class="muted">(not this PR)</span>' : '') + ' · ' + same + ' unchanged or skipped.';
      const win = data.ci_sample;
      const prodOnly = ddModels.reduce((s, m) => s + (m.rows_prod_only || 0) * sampleK(m), 0);
      const winTxt = win && (win.start || win.end)
        ? 'The CI build holds event-time data from <b>' + esc(win.start || '…') + '</b> up to, not including, <b>' + esc(win.end || 'today') + '</b> (dbt <code>--sample</code>); other rows exist only in prod and are not compared. Weekly or monthly totals that reach outside that period differ from prod for that reason alone.'
        : (prodOnly ? 'The CI build holds only part of prod: summed over these models, ' + fmtN(prodOnly) + ' prod rows are not in it and were not compared. The period it covers is not recorded in this report.' : '');
      el.innerHTML = '<ul class="pr-does" data-testid="pr-does">' + edited.map(line).join('') + '</ul><p data-testid="pr-does-downstream">' + downTxt + '</p>' +
        (winTxt ? '<p class="muted" data-testid="ci-window">' + winTxt + '</p>' : '');
      card.hidden = false;
    })();

    // Result per model: status, rows, how much of the table differs, columns.
    (function () {
      const el = document.getElementById('overview-results');
      const ciRows = Object.fromEntries(rowStats.map(r => [r.model, r.ci_rows]));
      const excluded = new Set(data.ci_excluded_modified || []);
      const changedTests = [...new Set(data.modified_tests || [])];
      const testsHtml = changedTests.length
        ? '<p data-testid="changed-tests">Changed tests: ' + changedTests.map(t => '<a href="' + tabUrl('test', encodeURIComponent(t)) + '" data-open-test="' + esc(t) + '"><code>' + esc(t) + '</code></a>').join(', ') + '</p>'
        : '';
      const removedTests = data.removed_tests || [];
      const removedHtml = removedTests.length
        ? '<p data-testid="removed-tests">Removed tests: ' + removedTests.map(t => '<code>' + esc(t) + '</code>').join(', ') + '</p>'
        : '';
      if (!modelNames.length) { el.innerHTML = testsHtml + removedHtml + '<p class="muted">' + (removedTests.length || (data.removed_models || []).length ? 'No models changed or compared.' : 'No models in this report.') + '</p>'; return; }
      const order = { error: 0, changed: 1, new: 2, noise: 3, identical: 4, skipped: 5, unknown: 6 };
      const sorted = [...modelNames].sort((a, b) => (order[modelState(a).cls] - order[modelState(b).cls]) || a.localeCompare(b));
      el.innerHTML = testsHtml + removedHtml + '<table data-testid="overview-results"><thead><tr><th>model</th><th>status</th><th>rows (build)</th><th>differs</th><th>columns</th></tr></thead><tbody>' + sorted.map(n => {
        const d = ddBy[n], st = modelState(n);
        const cols = d ? (d.columns || []) : [];
        const c = k => cols.filter(x => x.status === k).length;
        const colTxt = d && d.status !== 'error' ? '<span class="cc-add">+' + c('added') + '</span> <span class="cc-rem">−' + c('removed') + '</span> <span class="cc-chg">~' + c('changed') + '</span>' : '—';
        const rows = ciRows[n] != null ? ciRows[n] : (d && d.rows_ci != null ? d.rows_ci : null);
        const link = ddData.enabled ? '<a href="' + tabUrl('diff', encodeURIComponent(n)) + '" data-open="' + esc(n) + '"><code>' + esc(n) + '</code></a>' : '<code>' + esc(n) + '</code>';
        return '<tr class="' + (modified.has(n) ? 'row-modified' : 'row-upstream') + '"><td>' + link + '</td><td><span class="chip ' + st.cls + '">' + esc(st.label) + '</span>' +
          (st.note ? '<div class="muted" data-testid="skipped-parent-prod-only">' + esc(st.note) + '</div>' : '') +
          (excluded.has(n) ? ' <span class="chip skipped">ci_exclude</span>' : '') + '</td><td class="num">' + fmtN(rows) + '</td><td class="resbar">' + (d && d.status !== 'error' ? ddBar(d, false) : '') + '</td><td class="num">' + colTxt + '</td></tr>';
      }).join('') + '</tbody></table>';
    })();

    // ci_exclude callout — models skipped by DuckDB slim-CI.
    const ciExcludeBanner = document.getElementById('ci-exclude-banner');
    const ciExcluded = data.ci_excluded_modified || [];
    const ciLabel = (data.labels && data.labels.ci_exclude) || {};
    if (ciExcludeBanner) {
      if (!ciExcluded.length) {
        ciExcludeBanner.hidden = true;
        ciExcludeBanner.innerHTML = '';
      } else {
        const title = ciLabel.title || 'ci_exclude — not built in slim-CI';
        const tag = ciLabel.tag || 'ci_exclude';
        const body = ciLabel.body || '';
        // Highlight the tag token in the shared plain-text body.
        const bodyHtml = esc(body).split(esc(tag)).join('<code>' + esc(tag) + '</code>')
          .split('ci rows').join('<code>ci rows</code>');
        ciExcludeBanner.hidden = false;
        ciExcludeBanner.innerHTML = '<div class="ci-exclude-banner">'
          + '<div><strong>' + esc(title) + '</strong></div>'
          + '<p>' + bodyHtml + '</p>'
          + '<ul>' + ciExcluded.map(n => '<li><code>' + esc(n) + '</code></li>').join('') + '</ul></div>';
      }
    }

    // Incremental full-refresh gate — semantic history risk slim-CI cannot prove.
    const incrBanner = document.getElementById('incremental-gate-banner');
    const incrGate = data.incremental_full_refresh_gate || {};
    const incrLabel = (data.labels && data.labels.incremental_full_refresh) || {};
    if (incrBanner) {
      if (!incrGate.triggered) {
        incrBanner.hidden = true;
        incrBanner.innerHTML = '';
      } else {
        const title = incrLabel.title || 'Incremental full-refresh gate';
        const body = incrLabel.body || '';
        const incr = incrGate.incremental_modified || [];
        const consumers = incrGate.consumer_downstream || [];
        const checklist = incrGate.checklist || [];
        let lists = '<p><strong>Incremental models modified</strong></p><ul>'
          + incr.map(n => '<li><code>' + esc(n) + '</code></li>').join('') + '</ul>';
        if (consumers.length) {
          lists += '<p><strong>Consumer exports in impact</strong></p><ul>'
            + consumers.map(n => '<li><code>' + esc(n) + '</code></li>').join('') + '</ul>';
        }
        if (checklist.length) {
          lists += '<p><strong>Checklist</strong></p><ul>'
            + checklist.map(c => '<li>' + esc(c).replace(/`([^`]+)`/g, '<code>$1</code>') + '</li>').join('')
            + '</ul>';
        }
        incrBanner.hidden = false;
        incrBanner.innerHTML = '<div class="incremental-gate-banner">'
          + '<div><strong>' + esc(title) + '</strong></div>'
          + '<p>' + esc(body) + '</p>' + lists + '</div>';
      }
    }

    // Contract changes — breaking (type change / dropped column) and additive,
    // on contracted models. Always shown so the contract posture is explicit.
    const contractModels = (data.models || []).filter(m => m.contract_changes && ((m.contract_changes.breaking || []).length || (m.contract_changes.added || []).length));
    const contractCard = document.getElementById('contract-card');
    contractCard.hidden = !contractModels.length;
    if (contractModels.length) {
      document.getElementById('contract-root').innerHTML = contractModels.map(m => {
        const cc = m.contract_changes;
        const anyBreaking = (cc.breaking || []).length > 0;
        const sev = !cc.enforced
          ? '<span class="badge">not contracted</span>'
          : (anyBreaking ? '<span class="badge sev-breaking">breaking · contracted</span>' : '<span class="badge badge-add">additive · contracted</span>');
        let t = '<table><thead><tr><th>column</th><th>change</th><th>from</th><th>to</th><th>impact</th></tr></thead><tbody>';
        (cc.breaking || []).forEach(b => {
          t += '<tr><td><code>' + esc(b.column) + '</code></td><td>' + esc(b.kind) + '</td><td>' + esc(b.from || '—') + '</td><td>' + esc(b.to || '—') + '</td><td><span class="' + (cc.enforced ? 'fail-text' : 'muted') + '">' + (cc.enforced ? 'BREAKING' : 'changed') + '</span></td></tr>';
        });
        (cc.added || []).forEach(c => {
          t += '<tr><td><code>' + esc(c) + '</code> <span class="badge badge-add">new</span></td><td>added</td><td>—</td><td>—</td><td class="muted">additive</td></tr>';
        });
        t += '</tbody></table>';
        return '<div class="change-block"><code><strong>' + m.name + '</strong></code> ' + sev + t + '</div>';
      }).join('');
    }

    // Power BI / downstream exposures.
    const exposures = data.exposures || [];
    const exposuresCard = document.getElementById('exposures-card');
    exposuresCard.hidden = !exposures.length;
    if (exposures.length) {
      // With a data diff, split exposures by whether a model they read had its data changed by this PR.
      const known = exposures.some(e => Array.isArray(e.data_changed_by));
      const hit = known ? exposures.filter(e => (e.data_changed_by || []).length) : exposures;
      const calm = known ? exposures.filter(e => !(e.data_changed_by || []).length) : [];
      const row = e => '<tr><td><strong>' + esc(e.label || e.name) + '</strong></td><td>' + esc(e.type || '—') + '</td><td>' +
        (e.triggered_by || []).map(x => '<code' + ((e.data_changed_by || []).includes(x) ? ' class="c-chg"' : '') + '>' + esc(x) + '</code>').join(', ') + '</td><td>' +
        (e.url ? '<a href="' + e.url + '" target="_blank" rel="noopener">open ↗</a>' : '—') + '</td></tr>';
      const table = es => '<table><thead><tr><th>exposure</th><th>type</th><th>reads</th><th>link</th></tr></thead><tbody>' + es.map(row).join('') + '</tbody></table>';
      let t = known
        ? (hit.length ? '<p data-testid="exposures-hit"><strong>' + hit.length + '</strong> read data this PR changed (models in orange):</p>' + table(hit)
                      : '<p data-testid="exposures-hit">None of the ' + exposures.length + ' exposures reads data this PR changed: the models they read kept their rows and values' +
                        (ddModels.some(m => (m.columns || []).some(c => c.status === 'added')) ? ' (a new column was added; check the semantic model only if it should use it)' : '') + '.</p>')
        : table(hit);
      if (calm.length) t += '<details class="ddsame muted" data-testid="exposures-calm"><summary>' + calm.length + ' downstream, data unchanged by this PR</summary>' + table(calm) + '</details>';
      document.getElementById('exposures-root').innerHTML = t;
    }

    // Removed models.
    const removed = data.removed_models || [];
    const removedCard = document.getElementById('removed-card');
    if (removed.length) {
      removedCard.hidden = false;
      document.getElementById('removed-root').innerHTML = removed.map(r =>
        '<div class="change-block"><code><strong>' + esc(r.name) + '</strong></code> <span class="badge badge-del">' + (r.now_disabled ? 'switched off' : 'removed') + '</span>'
        + (r.was_disabled ? ' <span class="muted">was already switched off (<code>enabled=false</code>): nothing built it</span>' : '')
        + ((r.former_children || []).length ? '<div class="muted">was feeding: ' + r.former_children.map(c => '<code>' + esc(c) + '</code>').join(', ') + '</div>' : '<div class="muted">no downstream children</div>')
        + '</div>'
      ).join('');
    }

    const lineageCard = document.getElementById('lineage-card');
    const lineageModels = (data.models || []).filter(m => dag.has(m.name));

    if (!lineageModels.length) {
      lineageCard.innerHTML = '<p class="muted">No models in the impact subgraph.</p>';
    } else {
      let lhtml = '<h2>Model index</h2><table><thead><tr><th>model</th><th>role</th><th>parents</th><th>links</th></tr></thead><tbody>';
      lineageModels.forEach(m => {
        const dg = DOCGLOW_LIVE ? (m.docglow || {}) : {};
        const links = [
          dg.lineage ? '<a href="' + dg.lineage + '" target="_blank" rel="noopener">lineage</a>' : '',
          dg.overview ? '<a href="' + dg.overview + '" target="_blank" rel="noopener">overview</a>' : '',
          dg.sql ? '<a href="' + dg.sql + '" target="_blank" rel="noopener">sql</a>' : '',
        ].filter(Boolean).join(' · ');
        const role = modelRole(m.name);
        const parents = (m.parent_models || []).map(p => '<code>' + p + '</code>').join(', ') || '—';
        lhtml += '<tr><td><code>' + m.name + '</code></td><td>' + role + '</td><td>' + parents + '</td><td>' + (links || '—') + '</td></tr>';
      });
      lhtml += '</tbody></table>';
      lineageCard.innerHTML = lhtml;
    }

    const columnsRoot = document.getElementById('columns-root');
    const columnsEmpty = document.getElementById('columns-empty');
    // Only show Column Lineage for models that have field changes (added/removed/renamed).
    function fieldChangesFor(m) {
      const cc = m.column_changes || {};
      const ddCols = (ddBy[m.name] && ddBy[m.name].columns) || [];
      const added = new Set([...(cc.added || []), ...ddCols.filter(c => c.status === 'added').map(c => c.name)]);
      const removed = new Set([...(cc.removed || []), ...ddCols.filter(c => c.status === 'removed').map(c => c.name)]);
      return { added, removed };
    }
    const colModels = (data.models || []).filter(m => {
      const { added, removed } = fieldChangesFor(m);
      return added.size > 0 || removed.size > 0;
    }).sort((a, b) => (b.modified - a.modified));
    if (!colModels.length) {
      columnsEmpty.hidden = false;
    } else {
      columnsEmpty.hidden = true;
      colModels.forEach(m => {
        const edges = m.column_edges || [];
        const { added, removed } = fieldChangesFor(m);
        const card = document.createElement('div');
        card.className = 'card';
        card.dataset.model = m.name;
        const det = document.createElement('details');
        det.open = true;
        const parts = [];
        if (added.size) parts.push('+' + added.size + ' added');
        if (removed.size) parts.push('−' + removed.size + ' removed');
        det.innerHTML = '<summary><code>' + m.name + '</code> — ' + parts.join(', ') + '</summary>';
        const linAi = ddBy[m.name] && ddBy[m.name].ai_lineage_summary;
        let t = linAi ? '<div class="dd-ai" data-testid="diff-lineage-ai"><span class="dd-ai-tag">✦ AI-uitleg</span><p>' +
          esc(linAi).replace(/\*\*([^*]+)\*\*/g, '<b>$1</b>').replace(/`([^`]+)`/g, '<code>$1</code>') + '</p></div>' : '';
        t += '<table><thead><tr><th>change</th><th>output</th><th>source</th><th>transformation</th></tr></thead><tbody>';
        const addedEdges = edges.filter(e => added.has(e.output_column));
        const otherEdges = edges.filter(e => !added.has(e.output_column));
        const coveredAdded = new Set(addedEdges.map(e => e.output_column));
        addedEdges.forEach(e => {
          t += '<tr><td><span class="chip new">added</span></td><td><code>' + esc(e.output_column) + '</code></td><td><code>' + esc(e.source_table + '.' + e.source_column) + '</code></td><td>' + esc(e.transformation) + '</td></tr>';
        });
        [...added].filter(c => !coveredAdded.has(c)).forEach(c => {
          t += '<tr><td><span class="chip new">added</span></td><td><code>' + esc(c) + '</code></td><td class="muted">—</td><td class="muted">new column</td></tr>';
        });
        [...removed].forEach(c => {
          t += '<tr><td><span class="chip red">removed</span></td><td><code class="ddold">' + esc(c) + '</code></td><td class="muted">—</td><td class="muted">removed from model</td></tr>';
        });
        t += '</tbody></table>';
        // Unchanged columns stay out of the way: one closed line, their lineage inside.
        if (otherEdges.length) {
          t += '<details class="ddsame muted" data-testid="lineage-unchanged"><summary>' + new Set(otherEdges.map(e => e.output_column)).size + ' unchanged columns</summary><table><tbody>' +
            otherEdges.slice(0, 300).map(e => '<tr><td><code>' + esc(e.output_column) + '</code></td><td><code>' + esc(e.source_table + '.' + e.source_column) + '</code></td><td>' + esc(e.transformation) + '</td></tr>').join('') +
            (otherEdges.length > 300 ? '<tr><td colspan="3" class="muted">+' + (otherEdges.length - 300) + ' more source links…</td></tr>' : '') + '</tbody></table></details>';
        }
        det.innerHTML += t;
        card.appendChild(det);
        columnsRoot.appendChild(card);
      });
    }

    document.querySelectorAll('nav.tabs a').forEach(a => {
      a.href = tabUrl(a.dataset.tab);
    });

    const path = canonicalizePath();
    if (path !== null) {
      activateTab(tabFromPath(path));
    }

    window.addEventListener('popstate', () => {
      activateTab(tabFromPath(location.pathname.replace(/\/$/, '')));
    });
