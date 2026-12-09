    // Lineage tab: the impact DAG drawn in-page, each model coloured by what the data diff found.
    // Shares `data` and `esc` with ci_impact_page.js; needs no network.
    (function () {
      const host = document.getElementById('lin-graph');
      if (!host) return;
      const dd = data.datadiff || {};
      const modelBy = Object.fromEntries((data.models || []).map(m => [m.name, m]));

      // Nodes and edges: the impact graph, one hop of parents for context, and exposures as end nodes.
      const edges = (data.model_edges || []).map(e => ({ from: e.from, to: e.to }));
      const names = new Set([...(data.dag_models || []), ...edges.flatMap(e => [e.from, e.to])]);
      (data.exposures || []).forEach(x => {
        const id = 'exposure:' + (x.name || x.label);
        names.add(id);
        (x.triggered_by || []).forEach(t => { if (names.has(t)) edges.push({ from: t, to: id }); });
      });
      if (!names.size) { host.innerHTML = '<p class="muted">No models in the impact graph.</p>'; return; }

      const parents = {};
      edges.forEach(e => (parents[e.to] = parents[e.to] || []).push(e.from));
      const depth = {};
      const dep = (n, seen) => {
        if (depth[n] !== undefined) return depth[n];
        if (seen.has(n)) return 0;
        seen.add(n);
        return (depth[n] = Math.max(-1, ...(parents[n] || []).map(p => dep(p, seen))) + 1);
      };
      names.forEach(n => dep(n, new Set()));

      const status = n => n.startsWith('exposure:') ? { cls: 'exposure', label: 'exposure' } : modelState(n);
      const schemaBadge = n => {
        const c = (modelBy[n] || {}).column_changes || {};
        const a = (c.added || []).length, r = (c.removed || []).length;
        return (a ? '+' + a : '') + (a && r ? ' ' : '') + (r ? '−' + r : '') + ((a || r) ? ' cols' : '');
      };

      const W = 290, H = 54, GX = 70, GY = 22;
      const cols = {};
      names.forEach(n => (cols[depth[n]] = cols[depth[n]] || []).push(n));
      // Order each column by the mean row of its neighbours (a few down/up sweeps) so edges cross less.
      const children = {};
      edges.forEach(e => (children[e.from] = children[e.from] || []).push(e.to));
      const ds = Object.keys(cols).map(Number).sort((a, b) => a - b);
      ds.forEach(d => cols[d].sort());
      const rowOf = {};
      const index = () => ds.forEach(d => cols[d].forEach((n, i) => (rowOf[n] = i)));
      const sweep = (order, nb) => order.forEach(d => {
        const key = n => { const r = (nb[n] || []).filter(m => rowOf[m] !== undefined).map(m => rowOf[m]); return r.length ? r.reduce((a, b) => a + b, 0) / r.length : rowOf[n]; };
        const k = Object.fromEntries(cols[d].map(n => [n, key(n)]));
        cols[d].sort((a, b) => k[a] - k[b] || (a < b ? -1 : 1));
        cols[d].forEach((n, i) => (rowOf[n] = i));
      });
      index();
      for (let i = 0; i < 4; i++) { sweep(ds.slice(1), parents); sweep(ds.slice(0, -1).reverse(), children); }
      const pos = {};
      let maxRows = 0;
      Object.keys(cols).forEach(d => {
        cols[d].forEach((n, i) => { pos[n] = { x: 20 + d * (W + GX), y: 20 + i * (H + GY) }; });
        maxRows = Math.max(maxRows, cols[d].length);
      });
      const width = 40 + (Math.max(...Object.keys(cols).map(Number)) + 1) * (W + GX) - GX;
      const height = 40 + maxRows * (H + GY) - GY;
      const state = { col: null, zoom: null };

      // Columns the PR changed or dropped, and every model/column that reads them downstream.
      const feeds = {};
      (data.models || []).forEach(m => (m.column_edges || []).forEach(e => {
        const src = String(e.source_table || '').split('.').pop() + '.' + e.source_column;
        (feeds[src] = feeds[src] || []).push(m.name + '.' + e.output_column);
      }));
      const reach = start => {
        const seen = new Set(), todo = [start];
        while (todo.length) (feeds[todo.pop()] || []).forEach(k => { if (!seen.has(k)) { seen.add(k); todo.push(k); } });
        return [...seen];
      };
      const picks = [];
      (dd.models || []).forEach(m => (m.columns || []).forEach(c => {
        if (c.status === 'changed' || c.status === 'removed') picks.push({ model: m.model, col: c.name, status: c.status });
      }));

      // Zoom keeps the point under `at` (client coords) or the frame centre in place.
      function setZoom(z, at) {
        const sc = host.querySelector('.lin-scroll');
        z = Math.min(1.5, Math.max(0.2, z));
        if (!sc) { state.zoom = z; return draw(); }
        const r = sc.getBoundingClientRect();
        const ox = at ? at.x - r.left : sc.clientWidth / 2, oy = at ? at.y - r.top : sc.clientHeight / 2;
        const fx = (sc.scrollLeft + ox) / state.zoom, fy = (sc.scrollTop + oy) / state.zoom;
        state.zoom = z;
        draw();
        const n = host.querySelector('.lin-scroll');
        n.scrollLeft = fx * z - ox; n.scrollTop = fy * z - oy;
      }
      const fitZoom = () => Math.min(1, (host.clientWidth - 4) / width);
      host.addEventListener('click', e => {
        const b = e.target.closest('[data-zoom]');
        if (!b) return;
        const v = b.dataset.zoom;
        setZoom(v === 'in' ? state.zoom * 1.2 : v === 'out' ? state.zoom / 1.2 : v === 'fit' ? fitZoom() : 1);
      });

      function draw() {
        if (state.zoom === null) state.zoom = Math.max(0.6, fitZoom());
        const hit = state.col ? reach(state.col.model + '.' + state.col.col) : [];
        const hitModels = new Set(hit.map(k => k.split('.')[0]));
        const trim = s => s.length > 38 ? s.slice(0, 37) + '…' : s;
        let svg = '<svg class="lin-svg" width="' + width * state.zoom + '" height="' + height * state.zoom + '" viewBox="0 0 ' + width + ' ' + height + '" role="img" aria-label="Impact graph">' +
          '<defs><marker id="lin-arrow" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="7" markerHeight="7" orient="auto"><path class="lin-arrow" d="M0,0 L8,4 L0,8 z" fill="#8b95a5"/></marker></defs>';
        edges.forEach(e => {
          const a = pos[e.from], b = pos[e.to];
          if (!a || !b) return;
          const x1 = a.x + W, y1 = a.y + H / 2, x2 = b.x, y2 = b.y + H / 2, mx = (x1 + x2) / 2;
          svg += '<path class="lin-edge' + (hitModels.has(e.from) && hitModels.has(e.to) ? ' hit' : '') + '" data-from="' + esc(e.from) + '" data-to="' + esc(e.to) + '" d="M' + x1 + ',' + y1 + ' C' + mx + ',' + y1 + ' ' + mx + ',' + y2 + ' ' + x2 + ',' + y2 + '" marker-end="url(#lin-arrow)"/>';
        });
        names.forEach(n => {
          const p = pos[n], st = status(n), isExp = n.startsWith('exposure:');
          const label = isExp ? n.slice(9) : n;
          const badge = isExp ? '' : schemaBadge(n);
          const mod = (data.modified || []).includes(n);
          const body = '<g class="lin-node ' + st.cls + (mod ? ' modified' : '') + (hitModels.has(n) ? ' hit' : '') + '" data-model="' + esc(n) + '" data-status="' + st.cls + '" transform="translate(' + p.x + ',' + p.y + ')">' +
            '<title>' + esc(label) + ' — ' + esc(st.label) + (badge ? ' · ' + badge : '') + '</title>' +
            '<rect width="' + W + '" height="' + H + '" rx="8"/>' +
            '<text class="lin-name" x="10" y="22">' + (mod ? '★ ' : '') + esc(trim(label)) + '</text>' +
            '<text class="lin-sub" x="10" y="41">' + esc(st.label) + (badge ? ' · ' + esc(badge) : '') + '</text></g>';
          svg += isExp ? body : '<a href="' + tabUrl('diff', encodeURIComponent(n)) + '" data-open="' + esc(n) + '">' + body + '</a>';
        });
        svg += '</svg>';
        const prev = host.querySelector('.lin-scroll');
        const keep = prev ? [prev.scrollLeft, prev.scrollTop] : null;
        host.innerHTML = '<div class="lin-tools"><button type="button" data-zoom="out" aria-label="Zoom out">−</button><button type="button" data-zoom="in" aria-label="Zoom in">+</button>' +
          '<button type="button" data-zoom="fit">Fit</button><button type="button" data-zoom="1">100%</button><span class="muted">' + Math.round(state.zoom * 100) + '% · drag or hold the middle mouse button to pan · ctrl/⌘ + scroll to zoom</span></div>' +
          '<div class="lin-scroll" tabindex="0">' + svg + '</div>';
        const sc = host.querySelector('.lin-scroll');
        if (keep) [sc.scrollLeft, sc.scrollTop] = keep;
        wire(sc);

        const colEl = document.getElementById('lin-col');
        if (!colEl) return;
        let h = '';
        if (picks.length) {
          const byModel = {};
          picks.forEach(c => (byModel[c.model] = byModel[c.model] || []).push(c));
          h += '<h3 class="sec-title">Follow a changed column</h3><p class="muted lin-hint">Pick a column to light up every model that reads it.</p><div class="lin-picks" data-testid="lineage-picks">' +
            Object.keys(byModel).sort().map(m => {
              const open = state.col && state.col.model === m;
              return '<details class="lin-group"' + (open ? ' open' : '') + '><summary><code>' + esc(m) + '</code> <span class="muted">' + byModel[m].length + '</span></summary>' +
                byModel[m].map(c => '<button type="button" class="ddchip lin-pick' + (open && state.col.col === c.col ? ' on' : '') + '" data-model="' + esc(c.model) + '" data-col="' + esc(c.col) + '" data-status="' + c.status + '">' +
                  '<code>' + esc(c.col) + '</code>' + (c.status === 'removed' ? ' dropped' : '') + '</button>').join('') + '</details>';
            }).join('') + '</div>';
        }
        if (!picks.length) h += '<p class="muted">No changed or dropped columns to follow.</p>';
        if (state.col) {
          const dropped = state.col.status === 'removed';
          h += '<div class="lin-reach" data-testid="lineage-reach">' + (hit.length
            ? (dropped ? '<b class="c-rem">Breaking:</b> ' : '') + '<code>' + esc(state.col.col) + '</code> is read by ' + hit.map(k => '<code>' + esc(k) + '</code>').join(', ')
            : '<code>' + esc(state.col.col) + '</code> is not read by any model in this graph.') + '</div>';
        }
        colEl.innerHTML = h;
      }

      // Pan: hold the middle mouse button anywhere, or drag the empty background with the left button.
      // A drag that moved suppresses the click that follows, so a pan never opens a model.
      function wire(sc) {
        let drag = null, moved = false;
        sc.addEventListener('pointerdown', e => {
          const mid = e.button === 1, bg = e.button === 0 && !e.target.closest('.lin-node');
          if (!mid && !bg) return;
          e.preventDefault();
          drag = { x: e.clientX, y: e.clientY, l: sc.scrollLeft, t: sc.scrollTop, id: e.pointerId };
          moved = false;
          sc.setPointerCapture(e.pointerId);
          sc.classList.add('panning');
        });
        sc.addEventListener('pointermove', e => {
          if (!drag || e.pointerId !== drag.id) return;
          const dx = e.clientX - drag.x, dy = e.clientY - drag.y;
          if (Math.abs(dx) + Math.abs(dy) > 3) moved = true;
          sc.scrollLeft = drag.l - dx;
          sc.scrollTop = drag.t - dy;
        });
        const end = e => { if (drag && e.pointerId === drag.id) { drag = null; sc.classList.remove('panning'); } };
        sc.addEventListener('pointerup', end);
        sc.addEventListener('pointercancel', end);
        // Middle click on a node would open it in a new tab; only allow that when the mouse did not move.
        ['click', 'auxclick'].forEach(t => sc.addEventListener(t, e => { if (moved) { e.preventDefault(); e.stopPropagation(); moved = false; } }, true));
        sc.addEventListener('wheel', e => {
          if (!e.ctrlKey && !e.metaKey) return;
          e.preventDefault();
          setZoom(state.zoom * Math.exp(-e.deltaY * 0.002), { x: e.clientX, y: e.clientY });
        }, { passive: false });
        // Hover a model: highlight its own edges, fade the rest.
        const svgEl = sc.querySelector('svg');
        sc.addEventListener('pointerover', e => {
          const g = e.target.closest('.lin-node');
          if (!g || drag) return;
          const n = g.dataset.model;
          svgEl.classList.add('focus');
          svgEl.querySelectorAll('.lin-edge').forEach(p => p.classList.toggle('near', p.dataset.from === n || p.dataset.to === n));
        });
        sc.addEventListener('pointerout', e => {
          if (e.target.closest('.lin-node') && !(e.relatedTarget && e.relatedTarget.closest && e.relatedTarget.closest('.lin-node'))) svgEl.classList.remove('focus');
        });
      }

      document.getElementById('lin-legend').innerHTML = [
        ['changed', 'rows changed'], ['identical', 'identical'], ['new', 'new'], ['error', 'not built'], ['skipped', 'skipped — parents identical'], ['exposure', 'exposure'],
      ].map(([c, t]) => '<span class="lin-key"><i class="lin-swatch ' + c + '"></i>' + t + '</span>').join('') + '<span class="lin-key">★ edited in this PR</span>';

      document.getElementById('lineage').addEventListener('click', e => {
        const b = e.target.closest('.lin-pick');
        if (!b) return;
        const same = state.col && state.col.model === b.dataset.model && state.col.col === b.dataset.col;
        state.col = same ? null : { model: b.dataset.model, col: b.dataset.col, status: b.dataset.status };
        draw();
      });
      draw();
    })();
