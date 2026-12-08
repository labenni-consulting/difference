    // Test pages: per changed test, its failing rows on the CI build vs prod, and the old vs the new version on prod.
    // Shares `data`, `esc`, `fmtN`, `tabUrl` and `activateTab` with ci_impact_page.js.
    (function () {
      const td = data.test_diffs || null;
      const tdTests = (td && td.tests) || [];
      // Test names are not unique (unit tests on two models can share one): such a test is keyed by its unique_id, the rest by name.
      const nameCount = {};
      tdTests.forEach(t => { nameCount[t.name] = (nameCount[t.name] || 0) + 1; });
      const keyOf = t => nameCount[t.name] > 1 && t.unique_id ? t.unique_id : t.name;
      const labels = {};
      tdTests.forEach(t => { labels[keyOf(t)] = t.name; });
      (data.modified_tests || []).forEach(n => { if (!nameCount[n]) labels[n] = n; });
      const names = Object.keys(labels);
      const tree = document.getElementById('test-tree');
      const mainEl = document.getElementById('test-main');
      // Deleted tests have nothing left to run: listed under their own heading, not opened.
      const gone = data.removed_tests || [];
      const goneHtml = gone.length ? '<div class="side-group" data-group="removed"><span>removed</span><b>' + gone.length + '</b></div>' +
        gone.map(n => '<div class="sidenode" data-removed-test="' + esc(n) + '"><i class="dot removed"></i><span><code>' + esc(n).replace(/_/g, '_<wbr>') + '</code><small>deleted</small></span></div>').join('') : '';
      if (tree && gone.length) {
        document.getElementById('test-tree-label').hidden = false;
        tree.innerHTML = goneHtml;
      }
      if (mainEl && !names.length) {
        mainEl.innerHTML = '<p class="muted" data-testid="test-none">This PR changes no tests' + (gone.length ? '; it deletes ' + gone.length + ' (listed on the left).' : '.') + '</p>';
        return;
      }
      if (!tree || !mainEl) return;
      document.getElementById('test-tree-label').hidden = false;
      const byName = Object.fromEntries(tdTests.map(t => [keyOf(t), t]));
      const modelsInDiff = new Set(((data.datadiff && data.datadiff.models) || []).map(m => m.model));
      let current = null;

      const fails = s => s && s.failures != null ? fmtN(s.failures) + (s.truncated ? '+' : '') : '—';
      function testState(t) {
        if (!t) return { cls: 'unknown', label: td && !td.enabled ? 'not run' : 'not compared' };
        if (t.status === 'error') return { cls: 'error', label: 'error' };
        if (t.status === 'skipped') return { cls: 'skipped', label: 'not run' };
        const ovn = t.old_vs_new, cvp = t.ci_vs_prod;
        const diff = (ovn && ovn.identical === false) || (cvp && cvp.identical === false);
        const incomparable = (ovn && ovn.identical === null) || (cvp && cvp.identical === null);
        if (!diff && incomparable) return { cls: 'unknown', label: fails(t.prod) + ' failing on prod · not comparable' };
        return { cls: diff ? 'changed' : 'identical', label: fails(t.prod) + ' failing on prod' + (diff ? ' · result changed' : '') };
      }

      tree.innerHTML = names.map(n => {
        const st = testState(byName[n]);
        return '<a class="sidenode" href="' + tabUrl('test', encodeURIComponent(n)) + '" data-open-test="' + esc(n) + '"><i class="dot ' + st.cls + '"></i><span><code>' +
          esc(labels[n]).replace(/_/g, '_<wbr>') + '</code><small>' + esc(st.label) + '</small></span></a>';
      }).join('') + goneHtml;

      const cell = v => v === null || v === undefined ? '<em class="ddnull">null</em>' : esc(v);
      // `compared` = rows from a side-vs-side comparison, shaped {kind, values}; otherwise plain failing rows.
      function rowsTable(cols, rows, testid, compared) {
        if (!cols.length) return '<p class="muted">No columns.</p>';
        if (!rows.length) return '<p class="muted" data-testid="' + testid + '-empty">No failing rows.</p>';
        return '<div class="dd-scroll rows"><table class="ddrows" data-testid="' + testid + '"><thead><tr>' + cols.map(c => '<th><code>' + esc(c) + '</code></th>').join('') +
          '</tr></thead><tbody>' + rows.map(r => {
            const vals = compared ? r.values : r;
            const kind = compared ? (r.kind === 'added' ? 'added' : 'removed') : '';
            return '<tr class="ddrow ' + (kind || 'same') + '"' + (kind ? ' data-kind="' + kind + '"' : '') + '>' +
              cols.map(c => '<td>' + (kind ? '<span class="' + (kind === 'added' ? 'ddnew' : 'ddold') + '">' + cell(vals[c]) + '</span>' : cell(vals[c])) + '</td>').join('') + '</tr>';
          }).join('') + '</tbody></table></div>';
      }
      const sideErr = s => s && s.error ? '<p class="dd-warn">' + esc(s.error) + '</p>' : '';
      const more = (s, label) => s && s.failures > (s.rows || []).length ? '<p class="muted ddnote">First ' + fmtN(s.rows.length) + ' of ' + fails(s) + ' ' + label + '.</p>' : '';

      // a = the "before" side, b = the "after" side. added = only in b, removed = only in a.
      function cmpHtml(cmp, a, b, la, lb, testid) {
        let h = sideErr(a) + sideErr(b);
        if (!cmp) return h;
        if (cmp.identical === null) return h + '<p class="td-note" data-testid="' + testid + '-incomparable"><span class="chip unknown">not comparable</span> ' + esc(cmp.note || 'The two sides cannot be compared.') +
          ' ' + esc(la) + ': ' + fails(a) + ' failing rows, ' + esc(lb) + ': ' + fails(b) + '.</p>';
        if (cmp.note) return h + '<p class="td-note" data-testid="' + testid + '-note"><span class="chip identical">same result</span> ' + esc(cmp.note) +
          ' — both sides read the same tables, so they return the same ' + fails(b) + ' failing rows.</p>' + rowsTable(b.columns || [], b.rows || [], testid + '-rows') + more(b, 'failing rows');
        if (!cmp.same_columns) {
          return h + '<p class="td-note" data-testid="' + testid + '-cols"><span class="chip changed">other columns</span> The test returns different columns, so rows are shown side by side, not matched.</p>' +
            '<div class="td-cmp"><div><h4>' + esc(la) + ' — ' + fails(a) + ' failing rows</h4>' + rowsTable(a.columns || [], a.rows || [], testid + '-a') + more(a, 'rows') + '</div>' +
            '<div><h4>' + esc(lb) + ' — ' + fails(b) + ' failing rows</h4>' + rowsTable(b.columns || [], b.rows || [], testid + '-b') + more(b, 'rows') + '</div></div>';
        }
        h += '<p class="ddnums" data-testid="' + testid + '-counts">' + (cmp.identical ? '<span class="chip identical">same result</span> ' : '') +
          fmtN(cmp.both) + ' failing rows on both · <span class="c-add">+' + fmtN(cmp.only_b) + ' only ' + esc(lb) + '</span> · <span class="c-rem">−' + fmtN(cmp.only_a) + ' only ' + esc(la) + '</span></p>';
        if (cmp.identical) return h + rowsTable(b.columns || [], b.rows || [], testid + '-rows') + more(b, 'failing rows');
        const shownRows = (cmp.rows || []).length, differing = (cmp.only_a || 0) + (cmp.only_b || 0);
        return h + rowsTable(cmp.columns_b || [], cmp.rows || [], testid + '-rows', true) +
          (differing > shownRows ? '<p class="muted ddnote" data-testid="' + testid + '-more">First ' + fmtN(shownRows) + ' of ' + fmtN(differing) + ' differing rows.</p>' : '') +
          '<p class="muted ddnote">green = fails only ' + esc(lb) + ' · red = fails only ' + esc(la) + '</p>';
      }

      function sqlDiffHtml(t) {
        if (!t.sql_diff) return '';
        const cls = l => l[0] === '+' ? 'l-add' : (l[0] === '-' ? 'l-del' : (l[0] === '@' ? 'l-hunk' : ''));
        return '<section class="card"><h3 class="sec-title">Change to <code>' + esc(t.path || 'test file') + '</code></h3><pre class="dddiff" data-testid="test-sql-diff">' +
          t.sql_diff.split('\n').map(l => '<span class="' + cls(l) + '">' + esc(l || ' ') + '</span>').join('') + '</pre>' +
          (t.sql_diff_truncated ? '<p class="muted ddnote">Diff cut off — open the file for the rest.</p>' : '') + '</section>';
      }

      function render(name) {
        const t = byName[name];
        const label = labels[name] || name;
        const st = testState(t);
        let h = '<div data-testid="test-detail" data-test="' + esc(label) + '"><div class="crumb">Tests › <code>' + esc(label) + '</code></div>' +
          '<h2><code>' + esc(label) + '</code> <span class="chip ' + st.cls + '">' + esc(st.cls === 'changed' ? 'result changed' : st.label) + '</span></h2>';
        if (!t) {
          mainEl.innerHTML = h + '<p class="dd-warn" data-testid="test-unavailable">No result diff for this test' + (td && td.reason ? ': ' + esc(td.reason) : '') + '.</p></div>';
          return;
        }
        const meta = [esc(t.kind || 'test')];
        if (t.path) meta.push('<code>' + esc(t.path) + '</code>');
        if (t.severity) meta.push('severity <code>' + esc(t.severity) + '</code>');
        if ((t.models || []).length) meta.push('reads ' + t.models.map(m => modelsInDiff.has(m)
          ? '<a href="' + tabUrl('diff', encodeURIComponent(m)) + '" data-open="' + esc(m) + '"><code>' + esc(m) + '</code></a>'
          : '<code>' + esc(m) + '</code>').join(', '));
        h += '<div class="card"><p class="ddmeta" data-testid="test-meta">' + meta.join(' · ') + '</p>';
        if (t.reason) h += '<p class="dd-warn" data-testid="test-reason">' + esc(t.reason) + '</p>';
        if (t.status === 'skipped' || (t.status === 'error' && !t.prod)) { mainEl.innerHTML = h + '</div>' + sqlDiffHtml(t) + '</div>'; return; }
        h += '<div class="kpi-row" data-testid="test-kpis">' +
          '<div class="kpi"><div class="lbl">old test · prod</div><div class="val">' + (t.old ? fails(t.old) : '—') + '</div></div>' +
          '<div class="kpi"><div class="lbl">new test · prod</div><div class="val">' + fails(t.prod) + '</div></div>' +
          '<div class="kpi"><div class="lbl">new test · CI build</div><div class="val">' + fails(t.ci) + '</div></div></div>' +
          '<p class="muted ddnote">Failing rows — a dbt test passes when it returns none.</p></div>';
        h += '<section class="card" id="test-old-new"><h3 class="sec-title">Old vs new test — on prod data</h3>' +
          (t.old ? cmpHtml(t.old_vs_new, t.old, t.prod, 'old test', 'new test', 'test-old-new')
            : '<p class="muted" data-testid="test-old-new-none">' + esc(t.old_note || 'No old version to compare.') + '</p>') + '</section>';
        h += '<section class="card" id="test-ci-prod"><h3 class="sec-title">New test — CI build vs prod</h3>' +
          ((t.reads_rebuilt || []).length ? '<p class="muted td-note">Reads tables this PR rebuilt: ' + t.reads_rebuilt.map(m => '<code>' + esc(m) + '</code>').join(', ') + '</p>' : '') +
          cmpHtml(t.ci_vs_prod, t.prod, t.ci, 'prod', 'CI build', 'test-ci-prod') + '</section>';
        mainEl.innerHTML = h + sqlDiffHtml(t) + '</div>';
      }

      // A bare test name (overview links) maps to the first key with that label; a key (sidebar, #hash) stays as is.
      const resolve = name => Object.hasOwn(labels, name) ? name : (names.find(k => labels[k] === name) || name);
      function select(raw) {
        const name = resolve(raw);
        current = name;
        tree.querySelectorAll('.sidenode').forEach(a => a.classList.toggle('sel', a.dataset.openTest === name));
        if (window.ciMarkSelected) window.ciMarkSelected(null);
        render(name);
      }
      window.ciOpenTest = raw => {
        const name = resolve(raw);
        select(name);
        activateTab('test');
        history.pushState(null, '', tabUrl('test', encodeURIComponent(name)));
        window.scrollTo(0, 0);
      };
      const openModel = window.ciOpenModel;
      if (openModel) window.ciOpenModel = n => { tree.querySelectorAll('.sidenode').forEach(x => x.classList.remove('sel')); openModel(n); };
      document.addEventListener('click', e => {
        const a = e.target.closest('[data-open-test]');
        if (!a || e.metaKey || e.ctrlKey) return;
        e.preventDefault();
        window.ciOpenTest(a.dataset.openTest);
      });
      const onTestTab = () => (PATH_TABS[location.pathname.replace(/\/$/, '')] || new URLSearchParams(location.search).get('tab')) === 'test';
      function fromLocation() {
        if (!onTestTab()) { tree.querySelectorAll('.sidenode').forEach(a => a.classList.remove('sel')); return; }
        const n = decodeURIComponent((location.hash || '').slice(1));
        select(Object.hasOwn(labels, resolve(n)) ? n : names[0]);
      }
      window.addEventListener('popstate', fromLocation);
      window.addEventListener('hashchange', fromLocation);
      fromLocation();
    })();
