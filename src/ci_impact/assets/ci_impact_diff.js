    // Data diff tab: prod vs CI, row by row. Shares `data` and `esc` with ci_impact_page.js.
    (function () {
      const dd = data.datadiff || {};
      const models = dd.models || [];
      const skipped = dd.skipped || [];
      const mainEl = document.getElementById('diff-main');
      const sumEl = document.getElementById('diff-summary');

      const fmt = n => (n === null || n === undefined) ? '—' : Number(n).toLocaleString('en-US');
      // Sampled models count 1 in N keys: scale to an estimate and mark it, so a sample count is never read as the total.
      const k = m => (m.sampled && m.sampled.keep_one_in) || 1;
      const est = (m, n) => n === null || n === undefined ? '—' : (k(m) > 1 ? '≈' : '') + fmt(n * k(m));
      // Row-matched models count a changed row as one removed plus one added, so the larger side is the row count.
      const diffRows = m => m.matched_by === 'row' ? Math.max(m.rows_added || 0, m.rows_removed || 0) : (m.rows_changed || 0) + (m.rows_added || 0) + (m.rows_removed || 0);
      const impact = m => diffRows(m) * k(m);
      const state = { trans: null, model: null, kinds: new Set(['changed', 'added', 'removed']), column: null, q: '', cols: 'modified', fullCode: false };

      if (!dd.enabled) {
        document.getElementById('diff-layout').hidden = true;
        document.querySelectorAll('#secbar a[href^="#sec-"]').forEach(a => { a.hidden = true; });
        sumEl.innerHTML = '<span class="muted" data-testid="diff-disabled">Data diff not available' +
          (dd.reason ? ': ' + esc(dd.reason) : '') + ' — run <code>python -m ci_impact enrich-datadiff</code> (needs PG access).</span>';
        return;
      }

      const shown = models.filter(m => m.status !== 'identical' || m.dup_keys);
      const quiet = models.filter(m => m.status === 'identical' && !m.dup_keys);
      const byName = Object.fromEntries(models.map(m => [m.model, m]));
      const noise = models.filter(m => m.cause === 'not_pr');
      const tot = key => models.filter(m => m.cause !== 'not_pr').reduce((s, m) => s + (m[key] || 0) * k(m), 0);
      const anySampled = models.some(m => k(m) > 1);
      const pre = anySampled ? '≈' : '';
      sumEl.innerHTML = '<b>' + fmt(models.filter(m => m.status !== 'identical' && m.cause !== 'not_pr').length) + '</b> of ' + fmt(models.length + skipped.length) + ' models changed by this PR · ' +
        '<span class="c-chg">' + pre + fmt(tot('rows_changed')) + ' rows changed</span> · <span class="c-add">+' + pre + fmt(tot('rows_added')) +
        '</span> · <span class="c-rem">−' + pre + fmt(tot('rows_removed')) + '</span>' +
        (anySampled ? ' <span class="dd-sample" data-testid="diff-sample-note">≈ estimate from a ' + (models.some(m => k(m) > 1 && m.matched_by !== 'row') ? 'key' : 'row') + ' sample</span>' : '') +
        (tot('rows_prod_only') ? ' · <span class="muted" data-testid="diff-prod-only" title="The CI build holds only part of the data: rows that exist only in prod were not compared.">' +
          pre + fmt(tot('rows_prod_only')) + ' prod rows not in the CI build</span>' : '') +
        (noise.length ? ' · <span class="muted" data-testid="diff-noise-note">' + noise.length + ' more model' + (noise.length > 1 ? 's differ' : ' differs') + ' only from the partial CI data, not this PR</span>' : '');
      const fromPr = shown.filter(m => m.cause !== 'not_pr');
      const top = (fromPr.length ? fromPr : shown).reduce((b, m) => (!b || impact(m) > impact(b) ? m : b), null);

      const bar = ddBar;
      const same = (a, b) => (a === null || a === undefined ? null : String(a)) === b;
      const cellVal = v => v === null || v === undefined ? '<em class="ddnull">null</em>' : esc(v);
      const fmtAi = s => esc(s).replace(/\*\*([^*]+)\*\*/g, '<b>$1</b>').replace(/`([^`]+)`/g, '<code>$1</code>');
      function aiBox(text, testid, tag) {
        return text ? '<div class="dd-ai" data-testid="' + testid + '"><span class="dd-ai-tag">✦ ' + (tag || 'AI-samenvatting') + '</span><p>' + fmtAi(text) + '</p></div>' : '';
      }
      function aiSummaryHtml(m) {
        const s = m.ai_summary && (typeof m.ai_summary === 'string' ? m.ai_summary : m.ai_summary.summary);
        return aiBox(s, 'diff-ai-summary', 'AI-samenvatting');
      }

      function rowMatchesQuery(r, q) {
        if (!q) return true;
        const has = (v, t) => v !== null && v !== undefined && String(v).toLowerCase().includes(t);
        const vals = Object.entries(r.cells).flatMap(([c, x]) => [[c, x.old], [c, x.new]]).concat(Object.entries(r.same || {}));
        const i = q.indexOf(':');
        const col = i > 0 ? q.slice(0, i).trim() : '', t = i > 0 ? q.slice(i + 1).trim() : q;
        if (col) return vals.some(([c, v]) => c.toLowerCase().includes(col) && (!t || has(v, t)));
        return has(r.key, t) || vals.some(([, v]) => has(v, t));
      }

      function renderDiffCell(x, kind, cls) {
        const attr = cls ? ' class="' + cls + '"' : '';
        if (kind === 'added') return '<td' + attr + '><span class="ddnew">' + cellVal(x.new) + '</span></td>';
        if (kind === 'removed') return '<td' + attr + '><span class="ddold">' + cellVal(x.old) + '</span></td>';
        return '<td' + attr + '><span class="ddold">' + cellVal(x.old) + '</span><span class="ddarrow">→</span><span class="ddnew">' + cellVal(x.new) + '</span></td>';
      }

      function renderRowTr(r, cols, sameCols, withOther, schemaCols) {
        const keyHtml = '<code>' + esc(r.key) + '</code>';
        const keyCell = r.kind === 'added' ? '<span class="ddnew">' + keyHtml + '</span>' : (r.kind === 'removed' ? '<span class="ddold">' + keyHtml + '</span>' : keyHtml);
        const hotCells = cols.map(c => r.cells[c] ? renderDiffCell(r.cells[c], r.kind, '') : '<td class="ddmute">·</td>').join('');
        const sameCells = sameCols.map(c => {
          if (r.same && c in r.same) return '<td class="ddsamecol">' + cellVal(r.same[c]) + '</td>';
          if (r.cells && c in r.cells) return renderDiffCell(r.cells[c], r.kind, 'ddsamecol');
          return '<td class="ddmute">·</td>';
        }).join('');
        const other = withOther ? '<td class="ddother">' + (r.kind === 'changed' ? '' : Object.entries(r.cells).filter(([c]) => !cols.includes(c))
          .map(([c, x]) => esc(c) + ' ' + esc(r.kind === 'added' ? x.new : x.old)).join(' · ')) + '</td>' : '';
        const schemaCells = schemaCols.map(() => '<td class="ddmute" title="column exists on one side only — no value to compare">·</td>').join('');
        return '<tr class="ddrow ' + r.kind + '" data-kind="' + r.kind + '"><td>' + keyCell + '</td>' + hotCells + schemaCells + sameCells + other + '</tr>';
      }

      // A new column has no prod value and a dropped one no value in your build, so no row "differs" on them:
      // show them on a sample of rows both sides have.
      function schemaRowsHtml(m, q) {
        const rs = m.schema_rows || [];
        if (!rs.length) return '';
        const added = Object.keys(rs[0].added || {}), removed = Object.keys(rs[0].removed || {});
        const vis = rs.filter(r => !q || [r.key, ...Object.values(r.added || {}), ...Object.values(r.removed || {})].some(v => String(v).toLowerCase().includes(q)));
        const names = [...added, ...removed].map(c => '<code>' + esc(c) + '</code>').join(', ');
        const what = added.length && removed.length ? 'new and dropped columns' : added.length ? (added.length > 1 ? 'new columns' : 'new column') : (removed.length > 1 ? 'dropped columns' : 'dropped column');
        const clean = !(m.rows_changed || m.rows_added || m.rows_removed);
        let h = '<div class="ddschema" data-testid="diff-schema-rows"><p class="ddschema-lead">' + (added.length ? 'What your build puts in the ' : 'What prod held in the ') + what + ' ' + names +
          ' <span class="muted">— prod has no value to compare with' + (removed.length ? ' (or your build, for a dropped column)' : '') + ', so ' + (clean ? 'no row counts as changed. Every other column is equal on these rows.' : 'these show here and not above.') + '</span></p>';
        h += '<div class="dd-scroll rows"><table class="ddrows"><thead><tr><th>' + esc(m.key || 'key') + '</th>' +
          added.map(c => '<th><code>' + esc(c) + '</code> <span class="chip new">new column</span></th>').join('') +
          removed.map(c => '<th><code>' + esc(c) + '</code> <span class="chip red">dropped</span></th>').join('') + '</tr></thead><tbody>' +
          vis.map(r => '<tr><td><code>' + esc(r.key) + '</code></td>' + added.map(c => '<td><span class="ddnew">' + cellVal(r.added[c]) + '</span></td>').join('') +
            removed.map(c => '<td><span class="ddold">' + cellVal(r.removed[c]) + '</span></td>').join('') + '</tr>').join('') +
          (vis.length ? '' : '<tr><td colspan="' + (1 + added.length + removed.length) + '" class="muted">No rows match.</td></tr>') + '</tbody></table></div>';
        return h + '<p class="muted ddnote">First ' + fmt(rs.length) + ' of ' + fmt((m.rows_same || 0) + (m.rows_changed || 0)) + ' rows in both, by key' + ((m.sampled && m.sampled.keep_one_in) > 1 ? ' (key sample)' : '') + '.</p></div>';
      }

      // Why a new or dropped column has no changed rows, for when there is no sample of its values.
      function schemaNoteHtml(m, empty) {
        const only = (m.columns || []).filter(c => c.status === 'added' || c.status === 'removed');
        if (!only.length) return '';
        const names = only.map(c => '<code>' + esc(c.name) + '</code>').join(', ');
        const word = only.every(c => c.status === 'added') ? 'new' : only.every(c => c.status === 'removed') ? 'dropped' : 'new or dropped';
        return '<p class="dd-warn" data-testid="diff-rows-schema-only">' + (empty ? 'No row differs on the columns both sides have. ' : '') + names + (only.length > 1 ? ' are ' : ' is ') + word +
          ': one side has no value for it, so no row counts as changed and this table cannot show it. ' +
          'This report has no sample of its values; a newer CI run lists them here.</p>';
      }

      function rowsHtml(m) {
        const all = m.rows || [];
        const q = state.q.trim().toLowerCase();
        const vis = all.filter(r => state.kinds.has(r.kind) && rowMatchesQuery(r, q) &&
          (!state.column || (r.kind === 'changed' && state.column in r.cells)) &&
          (!state.trans || (r.kind === 'changed' && r.cells[state.trans.col] && same(r.cells[state.trans.col].old, state.trans.old) && same(r.cells[state.trans.col].new, state.trans.new))));
        // Modified: every column that changed, was added or was removed. All: those plus the unchanged ones.
        const allCols = state.cols === 'all';
        const colStatus = Object.fromEntries((m.columns || []).map(c => [c.name, c.status]));
        const hot = (m.columns || []).filter(c => ['changed', 'added', 'removed'].includes(c.status)).map(c => c.name);
        const cols = (state.column ? [state.column] : hot).filter(c => vis.some(r => c in r.cells));
        // An added or removed column has no value on the other side, so sample rows carry no cell for it.
        const schemaCols = state.column ? [] : hot.filter(c => !cols.includes(c) && colStatus[c] !== 'changed');
        const sameCols = allCols ? (m.columns || []).filter(c => c.status === 'same' && !cols.includes(c.name) && vis.some(r => (r.same && c.name in r.same) || (r.cells && c.name in r.cells))).map(c => c.name) : [];
        const withOther = !allCols && !state.column && vis.some(r => r.kind !== 'changed' && Object.keys(r.cells).some(c => !cols.includes(c)));
        const tot = { changed: m.rows_changed, added: m.rows_added, removed: m.rows_removed };
        let h = aiBox(m.ai_rows_summary, 'diff-rows-ai', 'AI-uitleg');
        if (!all.length && m.status === 'new') return h + '<p class="muted">New model in this build — ' + fmt(m.rows_ci) + ' rows.</p>';
        h += '<div class="ddfilters" role="group" aria-label="Row filters">' +
          ['changed', 'added', 'removed'].map(k => '<label class="ddchip ' + k + '"><input type="checkbox" data-kind="' + k + '"' + (state.kinds.has(k) ? ' checked' : '') + '> ' + k + ' <b>' + fmt(tot[k]) + '</b></label>').join('') +
          '<input type="search" id="dd-search" placeholder="Search keys and values, or column:value" value="' + esc(state.q) + '" aria-label="Search rows">' +
          '<span class="ddseg" role="radiogroup" aria-label="Columns" data-testid="diff-cols-toggle">' +
          [['modified', 'show modified columns'], ['all', 'show all columns']].map(([v, l]) =>
            '<label class="ddchip' + (state.cols === v ? ' on' : '') + '"><input type="radio" name="dd-cols" value="' + v + '"' + (state.cols === v ? ' checked' : '') + '> ' + l + '</label>').join('') + '</span>' +
          (state.column ? '<button type="button" class="ddchip on" id="dd-clear-col">' + esc(state.column) + (state.trans ? ' ' + esc(state.trans.label) : '') + ' ✕</button>' : '') + '</div>';
        if (!all.length) return h + (schemaRowsHtml(m, q) || schemaNoteHtml(m, true) || '<p class="muted">No sample rows.</p>');
        h += '<div class="dd-scroll rows"><table class="ddrows" data-testid="diff-rows"><thead><tr><th>' + esc(m.key || 'key') + '</th>' +
          cols.map(c => '<th><code>' + esc(c) + '</code>' + (colStatus[c] === 'added' ? ' <span class="chip new">new column</span>' : colStatus[c] === 'removed' ? ' <span class="chip red">dropped</span>' : '') + '</th>').join('') +
          schemaCols.map(c => '<th class="ddschemacol"><code>' + esc(c) + '</code> <span class="chip ' + (colStatus[c] === 'removed' ? 'red">dropped' : 'new">new column') + '</span></th>').join('') + sameCols.map(c => '<th class="ddsamecol"><code>' + esc(c) + '</code></th>').join('') + (withOther ? '<th>other columns</th>' : '') + '</tr></thead><tbody>';
        h += vis.map(r => renderRowTr(r, cols, sameCols, withOther, schemaCols)).join('');
        if (!vis.length) h += '<tr><td colspan="' + (cols.length + schemaCols.length + sameCols.length + 1 + (withOther ? 1 : 0)) + '" class="muted">No rows match.</td></tr>';
        h += '</tbody></table></div>';
        const total = (m.rows_changed || 0) + (m.rows_added || 0) + (m.rows_removed || 0);
        if (total > all.length) h += '<p class="muted ddnote">First ' + fmt(all.length) + ' of ' + fmt(total) + ' differing rows, by key.</p>';
        return h + (state.column ? '' : (schemaRowsHtml(m, q) || schemaNoteHtml(m, false)));
      }

      const num = v => v === null || v === undefined ? '—' : Math.abs(v) >= 1000 ? Math.round(v).toLocaleString('en-US') : String(Math.round(v * 100) / 100);
      // A value as text: values of numeric columns get thousands separators and keep every decimal (numeric arrives as text,
      // so no rounding through Number); text columns (codes, years, ids) stay as they are, whatever the value looks like.
      const NUMERIC_TYPE = /^(numeric|decimal|dec|u?(tiny|small|big|huge)?int(eger)?\d*|float\d*|double|real|money|number)\b/i;
      const showVal = (v, type) => {
        if (v === null || v === undefined) return 'NULL';
        if (typeof v === 'number') return v.toLocaleString('en-US', { maximumFractionDigits: 2 });
        const m = NUMERIC_TYPE.test(type || '') && /^(-?)(\d+)(\.\d+)?$/.exec(String(v));
        return m ? m[1] + m[2].replace(/\B(?=(\d{3})+(?!\d))/g, ',') + (m[3] || '') : String(v);
      };
      // How the column looks on each side, as a small table: only the measures that differ.
      function profileHtml(c) {
        const pr = c.profile; if (!pr || !pr.ci) return '';
        const a = pr.prod, b = pr.ci, rows = [];
        const pct = (x, n) => (100 * x / (n || 1)).toFixed(1) + '%';
        const delta = (x, y) => {
          if (typeof x !== 'number' || typeof y !== 'number' || x === y) return '';
          const d = y - x, r = x ? 100 * Math.abs(d / x) : null;
          const rel = r === null ? '' : ' (' + (d > 0 ? '+' : '−') + (r < 0.1 ? '<0.1' : r < 10 ? r.toFixed(1) : r.toFixed(0)) + '%)';
          return '<span class="' + (d > 0 ? 'c-add' : 'c-rem') + '">' + (d > 0 ? '+' : '−') + num(Math.abs(d)) + rel + '</span>';
        };
        const add = (label, x, y, fx) => { if (!a || x !== y) rows.push([label, a ? fx(x) : '', fx(y), a ? delta(x, y) : '']); };
        if (b.kind === 'bool') add('true', a && a.true, b.true, v => v == null ? '—' : fmt(v) + ' <span class="muted">(' + pct(v, (a && v === a.true ? a : b).n) + ')</span>');
        else if (b.kind === 'number') [['sum', 'sm'], ['average', 'av'], ['min', 'mn'], ['max', 'mx']].forEach(([l, k]) => add(l, a && a[k], b[k], num));
        else add('distinct values', a && a.distinct, b.distinct, fmt);
        if (!a || a.nulls !== b.nulls) add('NULL', a && a.nulls, b.nulls, fmt);
        if (!rows.length) return '';
        const basis = a ? (pr.basis === 'matched' ? 'on the ' + fmt(b.n) + ' rows in both' : 'whole column') : 'in your build, ' + fmt(b.n) + ' rows';
        return '<table class="ddprof" data-testid="diff-profile"><thead><tr><th>' + esc(basis) + '</th>' + (a ? '<th>prod</th>' : '') + '<th>yours</th>' + (a ? '<th>change</th>' : '') + '</tr></thead><tbody>' +
          rows.map(r => '<tr><td>' + r[0] + '</td>' + (a ? '<td class="num">' + r[1] + '</td>' : '') + '<td class="num">' + r[2] + '</td>' + (a ? '<td class="num">' + r[3] + '</td>' : '') + '</tr>').join('') + '</tbody></table>';
      }
      // A new column's most common values in your build.
      function valuesHtml(m, c) {
        if (!(c.values || []).length) return '';
        return '<div class="ddtrans" data-testid="diff-new-values"><span class="muted">values:</span> ' + c.values.map(v =>
          '<span class="ddval"><span class="ddnew">' + esc(showVal(v.value, c.type_ci)) + '</span> <span class="muted">× ' + est(m, v.rows) + '</span></span>').join(' ') + '</div>';
      }
      function builtHtml(m) {
        if (m.status === 'new' || m.status === 'no_key') return '';
        const b = m.built;
        if (!b || !b.prod || !b.ci) return '<span class="muted" data-testid="diff-built">build time unknown — a difference can also come from newer source data</span>';
        const t = x => String(x).replace('T', ' ').slice(0, 16);
        const gap = Math.abs(new Date(b.ci) - new Date(b.prod)) / 36e5;
        return '<span data-testid="diff-built">prod built ' + esc(t(b.prod)) + ' · yours built ' + esc(t(b.ci)) + '</span>' +
          (gap > 24 ? ' <span class="dd-sample" data-testid="diff-drift">⚠ ' + Math.round(gap) + ' h apart — some differences may be newer source data, not your change</span>' : '');
      }

      function schemaColNote(m, c) {
        if (c.status !== 'added' && c.status !== 'removed') return '';
        const side = c.status === 'added' ? 'Prod does not have this column' : 'Your build no longer has this column';
        const where = (m.schema_rows || []).length ? 'its values per row are under Rows below' : 'this report has no sample of its values';
        return '<div class="ddschema-note" data-testid="diff-col-schema-note">' + side + ', so there is nothing to compare: it counts as changed on no row, and ' + where + '.</div>';
      }

      function columnsHtml(m) {
        const allCols = m.columns || [];
        const keyCols = allCols.filter(c => c.status === 'key').map(c => c.name);
        const keyList = keyCols.length ? keyCols : (m.key ? m.key.split(',').map(s => s.trim()).filter(Boolean) : []);
        const cols = allCols.filter(c => c.status !== 'key');
        const hot = cols.filter(c => c.status !== 'same' && c.status !== 'ignored');
        const ign = cols.filter(c => c.status === 'ignored');
        const same = cols.filter(c => c.status === 'same');
        let h = aiBox(m.ai_columns_summary, 'diff-columns-ai', 'AI-uitleg');
        if (keyList.length) {
          const label = keyList.length > 1 ? 'composite primary key' : 'primary key';
          const src = m.key_source ? ' <span class="muted">(' + esc(m.key_source) + ')</span>' : '';
          h += '<p class="ddsame" data-testid="diff-keys"><span class="muted">' + label + ':</span> ' +
            keyList.map(k => '<code>' + esc(k) + '</code>').join(', ') + src + '</p>';
        }
        if (hot.length) {
          h += '<table class="ddcols" data-testid="diff-columns"><thead><tr><th>column</th><th>change</th><th>rows affected</th><th></th></tr></thead><tbody>' + hot.map(c => {
            const type = c.type_prod && c.type_ci && c.type_prod !== c.type_ci
              ? ' <span class="ddold">' + esc(c.type_prod) + '</span><span class="ddarrow">→</span><span class="ddnew">' + esc(c.type_ci) + '</span>'
              : (c.type_ci || c.type_prod ? ' <span class="muted">' + esc(c.type_ci || c.type_prod) + '</span>' : '');
            const chip = c.status === 'added' ? '<span class="chip new">new column</span>' : c.status === 'removed' ? '<span class="chip red">dropped</span>' : '<span class="chip changed">value changed</span>';
            const what = c.status === 'added' ? '<span class="muted">all rows</span><div class="muted ddsub">not compared</div>' : c.status === 'removed' ? '<span class="c-rem">all rows</span><div class="muted ddsub">not compared</div>' :
              '<span class="c-chg">' + est(m, c.changed_rows) + '</span>' + (c.pct_same != null ? ' <span class="muted">(' + (100 - c.pct_same).toFixed(1) + '%)</span>' : '') +
              (c.to_empty ? '<div class="c-rem" title="became NULL or UNKNOWN / NONE / N/A / INVALID">' + fmt(c.to_empty) + ' became empty</div>' : '');
            const trs = (c.transitions || []).length ? '<div class="ddtrans" data-testid="diff-transitions">' + c.transitions.map(t =>
              '<button type="button" class="ddtr' + (state.trans && state.trans.col === c.name && state.trans.old === t.old && state.trans.new === t.new ? ' on' : '') +
              '" data-col="' + esc(c.name) + '" data-old="' + esc(t.old === null ? '' : t.old) + '" data-new="' + esc(t.new === null ? '' : t.new) + '" data-null-old="' + (t.old === null ? 1 : 0) + '" data-null-new="' + (t.new === null ? 1 : 0) + '"><span class="ddold">' + esc(showVal(t.old, c.type_ci || c.type_prod)) + '</span><span class="ddarrow">→</span><span class="ddnew">' + esc(showVal(t.new, c.type_ci || c.type_prod)) + '</span> <span class="muted">× ' + est(m, t.rows) + '</span></button>').join(' ') + '</div>' : '';
            const ai = c.ai_explanation ? '<div class="ddcol-ai" data-testid="diff-col-ai">' + fmtAi(c.ai_explanation) + '</div>' : '';
            const cause = (c.caused_by || []).length ? '<div class="ddcause">← ' + c.caused_by.map(x => '<code>' + esc(x) + '</code>').join(', ') + '</div>' : '';
            const act = c.status === 'changed' ? '<button type="button" class="ddshow">' + (state.column === c.name ? 'show all rows' : 'show rows →') + '</button>' : '';
            return '<tr class="ddcolrow' + (c.status === 'changed' ? ' click' : '') + (state.column === c.name ? ' sel' : '') + '" data-col="' + esc(c.name) +
              '"><td><code>' + esc(c.name) + '</code>' + schemaColNote(m, c) + ai + trs + valuesHtml(m, c) + profileHtml(c) + cause + '</td><td>' + chip + type + '</td><td class="num">' + what + '</td><td>' + act + '</td></tr>';
          }).join('') + '</tbody></table>';
        }
        if (ign.length) h += '<p class="ddsame muted" data-testid="diff-ignored">' + ign.length + ' ignored: ' + ign.map(c => esc(c.name) + ' <span title="' + esc(c.reason || '') + '">(' + esc((c.reason || '').split(' (')[0]) + ')</span>').join(', ') + '</p>';
        if (same.length) h += '<details class="ddsame muted" data-testid="diff-unchanged"><summary>' + same.length + (m.matched_by === 'row' ? ' columns compared as part of whole rows, not one by one' : ' unchanged columns') + '</summary>' + same.map(c => esc(c.name) + (c.type_changed ? ' <span title="' + (m.matched_by === 'row' ? 'type changed; rows matched on their values' : c.changed_rows === null ? 'type changed; values not compared (no key)' : 'type changed, values equal when rounded') + '">(' + esc(c.type_prod) + ' → ' + esc(c.type_ci) + ')</span>' : '')).join(', ') + '</details>';
        return h;
      }

      function renderSqlDiffBlock(m, c) {
        const names = (m.columns || []).filter(x => x.status !== 'same' && x.status !== 'ignored' && x.status !== 'key').map(x => x.name);
        const hunks = [];
        c.sql_diff.split('\n').forEach(l => { if (l.startsWith('@@') || !hunks.length) hunks.push([]); hunks[hunks.length - 1].push(l); });
        const touches = h => names.some(n => h.some(l => (l[0] === '+' || l[0] === '-') && new RegExp('\\b' + n.replace(/[.*+?^${}()|[\]\\]/g, '\\$&') + '\\b', 'i').test(l)));
        const rel = hunks.filter(touches);
        const narrow = !state.fullCode && rel.length > 0 && rel.length < hunks.length;
        const shown = narrow ? rel : hunks;
        const toggle = rel.length && rel.length < hunks.length
          ? ' <label class="ddchip' + (state.fullCode ? ' on' : '') + '"><input type="checkbox" id="dd-fullcode"' + (state.fullCode ? ' checked' : '') + '> show full diff</label>' : '';
        const lineCls = l => l[0] === '+' ? 'l-add' : (l[0] === '-' ? 'l-del' : (l[0] === '@' ? 'l-hunk' : ''));
        return '<div class="ddcode-title">Change to <code>' + esc(c.path || 'model file') + '</code>' +
          (narrow ? ' <span class="muted" data-testid="diff-code-narrow">— ' + rel.length + ' of ' + hunks.length + ' changed blocks, the ones touching ' + names.slice(0, 4).map(n => '<code>' + esc(n) + '</code>').join(', ') + (names.length > 4 ? ' …' : '') + '</span>' : '') + toggle + '</div>' +
          '<pre class="dddiff" data-testid="diff-code-sql">' + shown.flat().map(l => '<span class="' + lineCls(l) + '">' + esc(l || ' ') + '</span>').join('') +
          '</pre>' + (c.sql_diff_truncated ? '<p class="muted ddnote">Diff cut off — open the file for the rest.</p>' : '');
      }

      function codeHtml(m, open) {
        const c = m.code || {};
        const cols = (m.columns || []).filter(x => x.code);
        const parts = [];
        if (c.sql_diff) parts.push(renderSqlDiffBlock(m, c));
        else if (m.origin === 'inherited') parts.push('<p class="muted ddnosql" data-testid="diff-code-none">This model\'s SQL did not change — its values move because of what it reads.</p>');
        if (cols.length) {
          const inner = cols.map(x => {
            const from = (x.code.sources || []).length ? ' <span class="muted">from ' + x.code.sources.map(s => '<code>' + esc(s) + '</code>').join(', ') + '</span>' : '';
            const body = x.code.expression ? '<pre>' + esc(x.code.expression) + '</pre>' : '<p class="muted ddnote">' + esc(x.code.kind) + '</p>';
            return '<div class="ddcol-code" data-col="' + esc(x.name) + '"><code>' + esc(x.name) + '</code> <span class="badge">' + esc(x.code.kind) + '</span>' + from + body + '</div>';
          }).join('');
          parts.push(c.sql_diff
            ? '<details class="ddcols-code" data-testid="diff-code-cols"><summary>How the ' + cols.length + ' changed columns are computed</summary>' + inner + '</details>'
            : '<div class="ddcode-title">How the changed columns are computed</div>' + inner);
        }
        if (!c.sql_diff && c.sql) {
          parts.push('<details class="ddcols-code" data-testid="diff-code-model"' + (cols.length ? '' : ' open') + '><summary>Model SQL' +
            (c.path ? ' (<code>' + esc(c.path) + '</code>)' : '') + '</summary><pre class="ddsql">' + esc(c.sql) + '</pre>' +
            (c.sql_truncated ? '<p class="muted ddnote">Cut off — open the file for the rest.</p>' : '') + '</details>');
        }
        return parts.length ? '<details class="ddcode" id="sec-code"' + (open ? ' open' : '') + ' data-testid="diff-code"><summary>Code behind this diff</summary>' + aiBox(m.ai_code_summary, 'diff-code-ai', 'AI-uitleg') + parts.join('') + '</details>' : '';
      }

      // Models that were not built have no prod/build pair: say how to get one instead of showing empty tables.
      function notBuiltHtml(m) {
        const local = !DOCGLOW_LIVE;
        return '<div class="notbuilt" data-testid="diff-notbuilt"><h3>Not built — nothing to compare yet</h3><p class="muted">' + esc(m.error || 'No built table for this model.') + '</p>' +
          (local ? '<p>Build it in your personal schema, then run <code>just ci-impact-local</code> again:</p><pre>just run-personal-model ' + esc(m.model) + '</pre>'
            : '<p>Check the slim-CI build log, or whether the model is tagged <code>ci_exclude</code>.</p>') + '</div>';
      }

      const KEYSRC = { meta: 'set in meta', config: 'set in config', model_constraint: 'primary key constraint', column_constraint: 'primary key constraint',
        unique_test: 'unique test', unique_combination_test: 'unique combination test' };

      function summaryWhyHtml(m) {
        if (m.status === 'identical' && m.origin === 'inherited') return 'Not edited — a parent changed, but this model\'s data did not';
        if (m.cause === 'not_pr') return '<span class="dd-warn dd-notpr" data-testid="diff-not-pr">' + esc(m.cause_note || 'Not from this PR.') + '</span>';
        if (m.origin === 'inherited' && (m.inherited_from || []).length) {
          return 'Not edited — changed because of ' + m.inherited_from.map(p => '<a href="#" class="ddjump" data-model="' + esc(p) + '"><code>' + esc(p) + '</code></a>').join(', ');
        }
        if (m.origin === 'new') return 'New model — no prod table to compare';
        return m.origin === 'own' ? 'Edited in this PR' : '';
      }

      function summaryMetaHtml(m, mat, rs) {
        const meta = [];
        if (mat) meta.push('<code>' + esc(mat) + '</code>');
        if (rs && rs.ci_schema) meta.push('schema <code>' + esc(rs.ci_schema) + '</code>');
        if (m.key && m.status !== 'new') meta.push('matched on <code>' + esc(m.key) + '</code>' + (KEYSRC[m.key_source] ? ' (' + KEYSRC[m.key_source] + ')' : ''));
        if (m.key && m.status !== 'new' && m.round_decimals != null) meta.push('numbers rounded to ' + m.round_decimals + ' decimals');
        const built = builtHtml(m);
        if (built) meta.push(built);
        if (rs && rs.prod_note) meta.push(esc(rs.prod_note));
        if ((mat === 'incremental' || mat === 'microbatch') && rs && rs.delta !== 0 && rs.delta != null) {
          meta.push('incremental — Δ may reflect a partial CI build');
        }
        return meta.length ? '<p class="ddmeta" data-testid="diff-meta">' + meta.join(' · ') + '</p>' : '';
      }

      function summaryWarningsHtml(m) {
        let w = '';
        if (m.matched_by === 'row' && m.declared_key) w += '<p class="dd-warn" data-testid="diff-declared-key">Declared key <code>' + esc(m.declared_key) + '</code> is missing from the CI build or is ignored — rows are matched on all their values instead. A row with one changed value counts as one added and one removed.</p>';
        else if (m.matched_by === 'row') w += '<p class="dd-warn" data-testid="diff-rowmatch">No key: rows are matched on all their values. A row with one changed value counts as one added and one removed. Declare a primary key, a <code>unique</code> test, or set <code>meta.pr_impact_pk</code> for a per-column diff.</p>';
        else if (m.status === 'no_key') w += '<p class="dd-warn" data-testid="diff-nokey">No key to match rows on — only row counts and columns are compared. Declare a primary key, a <code>unique</code> test, or set <code>meta.pr_impact_pk</code>.</p>';
        else if (m.error) w += '<p class="dd-warn" data-testid="diff-error">' + esc(m.error) + '</p>';
        if (m.dup_keys) w += '<p class="dd-warn" data-testid="diff-dup">Key <code>' + esc(m.key) + '</code> is not unique (prod: ' + fmt(m.dup_keys.prod) + ' keys, CI: ' + fmt(m.dup_keys.ci) + ' keys occur more than once). Those keys are left out of this diff.</p>';
        if (m.rows_prod_only) w += '<p class="dd-warn" data-testid="diff-prod-only-model">' + est(m, m.rows_prod_only) + ' rows exist only in prod. The CI build holds part of the data, so only the ' + (m.status === 'no_key' ? fmt(m.rows_ci) : m.matched_by === 'row' ? est(m, m.rows_same) : est(m, (m.rows_same || 0) + (m.rows_changed || 0))) + ' rows present on both sides are compared. A row this PR deletes would also land here.</p>';
        if (m.partial_values_warning) w += '<p class="dd-warn" data-testid="diff-partial-values">The CI build holds part of the data. Totals per week or month in this model can be lower than in prod, so changed rows may come from the partial build, not from this PR.</p>';
        if (m.sampled) w += '<p class="dd-warn" data-testid="diff-sampled">Compared on a 1-in-' + m.sampled.keep_one_in + (m.matched_by === 'row' ? ' row' : ' key') + ' sample (table too large to join in full). Counts marked ≈ are scaled up from it.</p>';
        return w;
      }

      function summaryKpisHtml(m, mat) {
        if (m.status === 'no_key') return '<p class="ddnums"><b>' + fmt(m.rows_prod) + ' → ' + fmt(m.rows_ci) + '</b> rows</p>';
        const cc = k => (m.columns || []).filter(c => c.status === k).length;
        if (m.status === 'new') {
          return '<div class="kpi-row"><div class="kpi"><div class="lbl">ci rows</div><div class="val c-add">' + fmt(m.rows_ci) + '</div></div>' +
            '<div class="kpi"><div class="lbl">columns</div><div class="val"><span class="cc-add">+' + cc('added') + '</span></div></div>' +
            '<div class="kpi"><div class="lbl">materialized</div><div class="val sm">' + esc(mat || '—') + '</div></div></div>';
        }
        const share = m.rows_prod ? ' <span class="muted">' + (100 * impact(m) / m.rows_prod).toFixed(1) + '%</span>' : '';
        const deltaSub = m.rows_added || m.rows_removed
          ? '<div class="muted">' + (m.rows_added ? '<span class="c-add">+' + est(m, m.rows_added) + '</span> ' : '') + (m.rows_removed ? '<span class="c-rem">−' + est(m, m.rows_removed) + '</span>' : '') + '</div>' : '';
        return '<div class="kpi-row"><div class="kpi"><div class="lbl">rows prod → build</div><div class="val sm">' + fmt(m.rows_prod) + ' → ' + fmt(m.rows_ci) + '</div></div>' +
          '<div class="kpi"><div class="lbl">rows changed</div><div class="val ' + (impact(m) ? 'c-chg' : '') + '">' + est(m, diffRows(m)) + share + '</div>' + deltaSub +
            (cc('added') || cc('removed') ? '<div class="muted ddsub" data-testid="diff-kpi-schema-note">not counted: ' + [cc('added') ? cc('added') + ' new' : '', cc('removed') ? cc('removed') + ' dropped' : ''].filter(Boolean).join(', ') +
              (cc('added') + cc('removed') > 1 ? ' columns' : ' column') + ' — prod has no value to compare</div>' : '') + '</div>' +
          '<div class="kpi"><div class="lbl">columns</div><div class="val"><span class="cc-add">+' + cc('added') + '</span> <span class="cc-rem">−' + cc('removed') + '</span> <span class="cc-chg">~' + cc('changed') + '</span></div></div>' +
          '<div class="kpi"><div class="lbl">' + (m.matched_by === 'row' ? 'compared as whole rows' : 'unchanged') + '</div><div class="val">' + cc('same') + ' <span class="muted sm">columns</span></div></div></div>' +
          bar(m, false) + '<p class="ddlegend ddnums">' + est(m, m.rows_same) + ' same' +
          (m.rows_changed ? ' · <span class="c-chg">' + est(m, m.rows_changed) + ' changed</span>' : '') + (m.rows_added ? ' · <span class="c-add">+' + est(m, m.rows_added) + '</span>' : '') +
          (m.rows_removed ? ' · <span class="c-rem">−' + est(m, m.rows_removed) + '</span>' : '') + ' <span class="muted">(grey same · orange changed · green new · red removed)</span></p>';
      }

      function renderMain() {
        const m = byName[state.model];
        if (!m) { mainEl.innerHTML = '<p class="muted">Select a model.</p>'; return; }
        const st = modelState(m.model);
        const rs = (data.row_stats || []).find(r => r.model === m.model);
        const dm = (data.models || []).find(x => x.name === m.model);
        const mat = dm && dm.materialized;
        let h = '<div data-testid="diff-detail" data-model="' + esc(m.model) + '"><section id="sec-summary"><div class="crumb">Data diff › <code>' + esc(m.model) + '</code></div>' +
          '<h2><code>' + esc(m.model) + '</code> <span class="chip ' + st.cls + '">' + (st.cls === 'changed' ? 'changed' : esc(st.label)) + '</span></h2>' +
          '<p class="ddwhy">' + summaryWhyHtml(m) + '</p><div class="card">' + summaryMetaHtml(m, mat, rs);
        if (m.status === 'error') { mainEl.innerHTML = h + '</div></section>' + notBuiltHtml(m) + codeHtml(m, false) + '</div>'; return; }
        h += summaryWarningsHtml(m) + aiSummaryHtml(m) + summaryKpisHtml(m, mat) + '</div></section>';
        const cols = columnsHtml(m);
        if (cols) h += '<section id="sec-columns" class="card"><h3 class="sec-title">Columns</h3>' + cols + '</section>';
        if (m.status === 'changed' || (m.rows && m.rows.length) || m.ai_rows_summary) h += '<section id="sec-rows" class="card"><h3 class="sec-title">Rows — prod ↔ build</h3>' + rowsHtml(m) + '</section>';
        mainEl.innerHTML = h + codeHtml(m, true) + '</div>';
      }

      // Column-lineage cards are rendered for models with field changes; show only when the selected model has them.
      function scopeCards() {
        const root = document.getElementById('columns-root');
        const sec = document.getElementById('columns');
        if (!root || !sec) return;
        let any = false;
        root.querySelectorAll(':scope > [data-model]').forEach(c => { c.hidden = c.dataset.model !== state.model; any = any || !c.hidden; });
        sec.hidden = !any;
      }

      function select(name, push) {
        if (!byName[name]) return;
        if (state.model !== name) { state.column = null; state.trans = null; state.q = ''; }
        state.model = name;
        ciMarkSelected(name);
        renderMain();
        scopeCards();
        document.querySelectorAll('#secbar a').forEach(a => {
          const t = document.querySelector(a.getAttribute('href'));
          a.hidden = !t || t.hidden;
        });
        if (push) history.replaceState(null, '', location.pathname + location.search + '#' + encodeURIComponent(name));
      }
      window.ciOpenModel = name => {
        if (!byName[name]) return;
        select(name, false);
        activateTab('diff');
        history.pushState(null, '', tabUrl('diff', encodeURIComponent(name)));
        window.scrollTo(0, 0);
      };
      window.addEventListener('hashchange', () => { const n = decodeURIComponent(location.hash.slice(1)); if (byName[n]) select(n, false); });
      document.getElementById('secbar').addEventListener('click', e => {
        const a = e.target.closest('a'); if (!a) return;
        e.preventDefault();
        const t = document.querySelector(a.getAttribute('href'));
        if (t) { if (t.tagName === 'DETAILS') t.open = true; t.scrollIntoView({ behavior: 'smooth', block: 'start' }); }
      });

      mainEl.addEventListener('click', e => {
        const j = e.target.closest('.ddjump');
        if (j) { e.preventDefault(); select(j.dataset.model, true); return; }
        const tr = e.target.closest('.ddtr');
        if (tr) {
          const old = tr.dataset.nullOld === '1' ? null : tr.dataset.old, nw = tr.dataset.nullNew === '1' ? null : tr.dataset.new;
          const was = state.trans && state.trans.col === tr.dataset.col && state.trans.old === old && state.trans.new === nw;
          state.trans = was ? null : { col: tr.dataset.col, old: old, new: nw, label: tr.dataset.old + ' → ' + tr.dataset.new };
          state.column = was ? null : tr.dataset.col; renderMain(); return;
        }
        const row = e.target.closest('.ddcolrow.click');
        if (row) { const on = state.column !== row.dataset.col; state.column = on ? row.dataset.col : null; renderMain(); if (on) { const r = document.getElementById('sec-rows'); if (r) r.scrollIntoView({ behavior: 'smooth', block: 'start' }); } return; }
        if (e.target.id === 'dd-clear-col') { state.column = null; state.trans = null; renderMain(); }
      });
      mainEl.addEventListener('change', e => {
        if (e.target.id === 'dd-fullcode') { state.fullCode = e.target.checked; renderMain(); return; }
        if (e.target.name === 'dd-cols') { state.cols = e.target.value; renderMain(); return; }
        const k = e.target.dataset && e.target.dataset.kind;
        if (!k) return;
        e.target.checked ? state.kinds.add(k) : state.kinds.delete(k);
        renderMain();
      });
      mainEl.addEventListener('input', e => {
        if (e.target.id !== 'dd-search') return;
        state.q = e.target.value;
        const pos = e.target.selectionStart;
        renderMain();
        const el = document.getElementById('dd-search');
        el.focus(); el.setSelectionRange(pos, pos);
      });

      let pan = null;
      mainEl.addEventListener('mousedown', e => {
        if (e.button !== 1) return;
        const box = e.target.closest('.dd-scroll');
        if (!box) return;
        e.preventDefault();
        pan = { box, x: e.clientX, y: e.clientY, sl: box.scrollLeft, st: box.scrollTop };
        box.classList.add('dd-panning');
      });
      window.addEventListener('mousemove', e => {
        if (!pan) return;
        pan.box.scrollLeft = pan.sl - (e.clientX - pan.x);
        pan.box.scrollTop = pan.st - (e.clientY - pan.y);
      });
      const stopPan = () => {
        if (!pan) return;
        pan.box.classList.remove('dd-panning');
        pan = null;
      };
      window.addEventListener('mouseup', e => { if (e.button === 1) stopPan(); });
      window.addEventListener('blur', stopPan);
      mainEl.addEventListener('auxclick', e => { if (e.button === 1 && e.target.closest('.dd-scroll')) e.preventDefault(); });

      const fromHash = decodeURIComponent((location.hash || '').slice(1));
      const first = byName[fromHash] ? fromHash : (top || shown[0] || models[0] || {}).model;
      if (first) select(first, false);
      else { mainEl.innerHTML = '<p class="muted">No model has differing data.</p>'; }
    })();
