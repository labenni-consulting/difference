"""Data diff of a PR as one GitHub comment (Dutch), built from ``ci_impact.json``.

The models the PR itself changes are shown open; what depends on them, and differences
that do not come from the PR, are folded with the reason. A comment sits outside the login
of the impact page and is mailed to subscribers, so it never holds personal data:

- values of a column are shown only when the payload says what is personal data (``pii``,
  from ``meta.pii: true`` in the dbt project) and neither this column name nor its model is
  in it (on prod or in the PR); an older payload without ``pii`` gives counts only;
- names that look like personal data (``NAME_PII``) are hidden too, tagged or not;
- ``comment_allowed_columns`` in the config (name patterns) overrules both for a column, not
  for a model marked as a whole;
- sample rows follow the same rules per column; the key is
  one text in the report, and when it cannot be split per column one hidden column hides it all;
- error texts are never used.
"""
from __future__ import annotations

import argparse
import copy
import json
import re
import sys
from collections import defaultdict
from fnmatch import fnmatch
from os.path import commonprefix
from pathlib import Path
from typing import Any, Callable

from .payload import load_config
from .triage import has_value_change, is_partial, triage

MAX_CHARS = 60_000  # GitHub refuses a comment above 65,536
MAX_CELL = 40
LEAD = 10  # characters shown before the first difference of two long texts
# Matched against the normalised name (see ``_normalise``). The anchored ones are too common as part of a
# business column (``location_name_2``, ``credit_note_no``).
NAME_PII = re.compile(
    r"(^|_)(first_?name|last_?name|middle_name|surname|initials|infix|full_name|search_name|customer_name|"
    r"(sell|bill|ship)_to_name|account_holder_name|wearer_name|manager_names?|e_?mails?|e_?mail_?address|phone|"
    r"phone_?number|telephone|mobile|fax|address|street|house_no|post_?code|postal|birth|birth_?date|dob|bsn|"
    r"gender|salutation|iban|cashier|employee_(no|id|name)s?|personnel_number|social_media|contact|remarks?)(_|$)"
    r"|^(name_2|comments?|notes?)$",
    re.I,
)
# Numbers that are a code, a key or a moment: their total says nothing.
NOT_SUMMED = re.compile(
    r"(^|_)(id|no|nr|number|key|sk|code|year|month|week|quarter|day|date|rank|rn|version|pct|percentage|rate|ratio|"
    r"avg|average|price|multiplier)(_|$)", re.I)
_NOT_BUILT = "no built table"
Visible = Callable[[str, str], bool]  # (model, column)
Groups = dict[str, list[dict[str, Any]]]  # see ``group_models``


def _n(value: Any) -> str:
    return f"{value:,}".replace(",", ".") if isinstance(value, int) else "—"


def _count(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def _clean(value: Any) -> str:
    if isinstance(value, bool):
        value = str(value).lower()  # as the database writes it in the value counts
    return re.sub(r"\s+", " ", str(value)).strip()


def _value(value: Any, start: int = 0) -> str:
    """One value as code, cut at ``MAX_CELL``; ``start`` leaves out the text before it."""
    if value is None:
        return "_leeg_"
    text = _clean(value)
    if not text:
        return "_lege tekst_"
    if start:
        text = "…" + text[start:]
    text = text.replace("`", "'").replace("|", "\\|")
    if len(text) > MAX_CELL:
        text = text[: MAX_CELL - 1].rstrip("\\") + "…"
    return f"`{text}`"


def _pair(old: Any, new: Any) -> str:
    """``old → new``; long texts that first differ near or after the cut start just before that point."""
    start = 0
    if old is not None and new is not None:
        a, b = _clean(old), _clean(new)
        same = len(commonprefix([a, b]))
        if a and b and a != b and max(len(a), len(b)) > MAX_CELL and same > MAX_CELL // 2:
            start = same - LEAD
    return f"{_value(old, start)} → {_value(new, start)}"


def _fold(title: str, body: list[str]) -> list[str]:
    return [f"<details><summary>{title}</summary>", "", *body, "", "</details>", ""]


def _normalise(name: str) -> str:
    """``First Name``, ``firstName``, ``first.name`` and ``First-Name`` as ``first_name``."""
    name = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", name)
    name = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name)
    return re.sub(r"[\s._-]+", "_", name).strip("_").lower()


def value_filter(payload: dict[str, Any], cfg: dict[str, Any]) -> Visible:
    """Which columns of a model may show values. See the module docstring."""
    allowed = [str(p) for p in cfg.get("comment_allowed_columns") or []]
    pii = payload.get("pii")
    tagged = {_normalise(c) for c in pii["columns"]} if pii else set()

    def visible(model: str, column: str) -> bool:
        if pii is None or model in pii["models"]:
            return False
        name = _normalise(column)
        if any(fnmatch(n, p.lower()) for p in allowed for n in (column.lower(), name)):
            return True
        return column.lower() not in pii["columns"] and name not in tagged and not NAME_PII.search(name)

    return visible


def _changes(model: dict[str, Any]) -> list[dict[str, Any]]:
    order = {"changed": 0, "added": 1, "removed": 2}
    cols = [c for c in model.get("columns") or [] if c.get("status") in order]
    return sorted(cols, key=lambda c: (order[c["status"]], -(c.get("changed_rows") or 0)))


def _column(c: dict[str, Any]) -> str:
    if c["status"] == "added":
        return f"➕ `{c['name']}`"
    if c["status"] == "removed":
        return f"➖ `{c['name']}`"
    return f"`{c['name']}` ({_n(c['changed_rows'])})" if c.get("changed_rows") else f"`{c['name']}` (type)"


def _counts_equal(m: dict[str, Any]) -> bool:
    """Without a key only row counts and the column list are compared; here neither differs."""
    return (m["status"] == "no_key" and not (m.get("rows_added") or m.get("rows_removed"))
            and not any(c.get("status") in ("added", "removed") for c in m.get("columns") or []))


def _dups_known(m: dict[str, Any]) -> bool:
    """Equal on the unique keys of a partial build, and no key repeats more often than in prod.

    On a full build the table counts as different: the check of the whole table already failed, on
    the duplicate rows or on noise that rounding hides (that check does not round).
    """
    return m["status"] == "identical" and bool(m.get("dup_keys")) and m.get("dup_keys_grown") == 0


def _differs(m: dict[str, Any]) -> bool:
    """Did the comparison find a difference in rows or values?"""
    if m["status"] == "error" or _counts_equal(m) or _dups_known(m):
        return False
    if m["status"] == "identical" and not m.get("dup_keys"):
        return False
    return has_value_change(m)


def _in_pr(path: str | None, changed_files: set[str]) -> bool:
    """``path`` is relative to the dbt project, the changed files to the repo root."""
    return path is not None and any(f == path or f.endswith("/" + path) for f in changed_files)


def _rows_changed(m: dict[str, Any]) -> str:
    """The cell "Rijen gewijzigd", with its footnote marks."""
    both = (m.get("rows_same") or 0) + (m.get("rows_changed") or 0)
    if m["status"] == "new":
        changed = "nieuwe tabel"
    elif m["status"] == "no_key":
        changed = "— ³"
    elif m.get("matched_by") == "row":
        changed = "— ²"
    else:
        changed = f"{_n(m.get('rows_changed') or 0)} van {_n(both)}"
        if m.get("rows_changed"):
            pct = 100 * m["rows_changed"] / both
            if pct < 1:
                changed += " (<1%)"
            elif m["rows_changed"] < both and f"{pct:.0f}" == "100":
                changed += " (>99%)"
            else:
                changed += f" ({pct:.0f}%)"
    if m.get("sampled"):
        changed += " ¹"
    if m.get("dup_keys"):
        changed += f" · dubbele sleutels: prod {_n(m['dup_keys']['prod'])}, deze PR {_n(m['dup_keys']['ci'])} ⁴"
    return changed


def _table(models: list[dict[str, Any]], partial: bool, max_columns: int) -> list[str]:
    gone_head, gone_rule = ("", "") if partial else (" Rijen weg |", "---|")
    lines = [
        f"| Tabel | Rijen gewijzigd | Rijen nieuw |{gone_head} Kolommen (rijen) |",
        f"|---|---|---|{gone_rule}---|",
    ]
    for m in models:
        cols = _changes(m)
        names = ", ".join(_column(c) for c in cols[:max_columns]) or "—"
        if len(cols) > max_columns:
            names += f" en {len(cols) - max_columns} meer"
        gone = "" if partial else f" {_n(m.get('rows_removed') or 0)} |"
        lines.append(f"| `{m['model']}` | {_rows_changed(m)} | {_n(m.get('rows_added') or 0)} |{gone} {names} |")
    return [*lines, ""]


def _number(value: float) -> str:
    """A total in Dutch notation: ``2.000.000``, and with decimals below a thousand: ``402,50``."""
    whole = float(value).is_integer() or abs(value) >= 1000
    text = f"{value:,.0f}" if whole else f"{value:,.2f}"
    return text.translate(str.maketrans(",.", ".,"))


def _total(c: dict[str, Any]) -> str | None:
    """``totaal 2.000.000 → 1.900.000 (−5,0%)`` for a column whose values can be added up."""
    profile = c.get("profile") or {}
    old, new = ((profile.get(side) or {}).get("sm") for side in ("prod", "ci"))
    if old is None or new is None or NOT_SUMMED.search(_normalise(c["name"])):
        return None
    if round(old, 2) == round(new, 2):
        return f"totaal blijft {_number(old)}"
    pct = ""
    if round(old, 2):
        change = 100 * (new - old) / abs(old)
        digits = 0 if abs(change) >= 10 else 1
        size = f"{abs(change):.{digits}f}".replace(".", ",")
        sign = "+" if change > 0 else "−"
        pct = f" ({sign}{size}%)" if float(size.replace(",", ".")) else " (<0,1%)"
    return f"totaal {_number(old)} → {_number(new)}{pct}"


def _changed_values(c: dict[str, Any]) -> tuple[list[str], str]:
    """What the values of a changed column did, and in how many rows.

    The most common change speaks for the column when it covers half of the changed rows. Below
    that the total is added, and a change in less than 1 in 20 rows is left out for it.
    """
    pairs, changed = c.get("transitions") or [], c.get("changed_rows") or 0
    if not pairs:
        return [], ""
    top, rows = pairs[0], pairs[0].get("rows") or 0
    pair = _pair(top.get("old"), top.get("new"))
    share = rows / changed if changed else 1
    total = _total(c) if share < 0.5 else None
    if total and share < 0.05:
        return [f"veel verschillende waarden, {total} ⁵"], _n(changed)
    return [pair, *([f"{total} ⁵"] if total else [])], f"{_n(rows)} van {_n(changed)}" if changed else _n(rows)


def _values(m: dict[str, Any], visible: Visible, max_columns: int) -> list[str]:
    """One line per changed, new or dropped column."""
    rows: list[str] = []
    for c in _changes(m)[:max_columns]:
        name, count = f"`{c['name']}`", ""
        if c["status"] == "removed":
            rows.append(f"| ➖ {name} | kolom vervalt | |")
            continue
        if c["status"] == "added":
            name = f"➕ {name}"
            top = c.get("values") or []
            shown = [", ".join(f"{_value(v.get('value'))} ({_n(v.get('rows'))})" for v in top[:3])] if top else []
        else:
            shown, count = _changed_values(c)
        if shown and not visible(m["model"], c["name"]):
            shown, count = ["_verborgen_"], ""
        if c.get("type_changed"):
            shown.insert(0, f"type {c.get('type_prod')} → {c.get('type_ci')}")
        if shown:
            rows.append(f"| {name} | {'<br>'.join(shown)} | {count} |")
    return ["| Kolom | Vaakste wijziging (prod → deze PR) | Rijen |", "|---|---|---|", *rows, ""] if rows else []


def _pick_rows(m: dict[str, Any], columns: list[str], limit: int) -> list[dict[str, Any]]:
    """Up to ``limit`` sample rows: first one per combination of changed columns, the most common first.

    New and dropped rows get up to 2 places each, so they are never crowded out.
    """
    by_kind: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in m.get("rows") or []:
        by_kind[r.get("kind") or ""].append(r)
    extra = [r for kind in ("added", "removed") for r in by_kind[kind][:min(2, limit - 1)]]
    combos: dict[tuple[str, ...], list[dict[str, Any]]] = defaultdict(list)
    for r in by_kind["changed"]:
        combo = tuple(c for c in columns if c in (r.get("cells") or {}))
        if combo:
            combos[combo].append(r)
    ordered = sorted(combos.values(), key=len, reverse=True)
    depth = max(map(len, ordered), default=0)
    changed = [rows[i] for i in range(depth) for rows in ordered if i < len(rows)]
    if not changed:
        extra = [r for kind in ("added", "removed") for r in by_kind[kind][:limit]]
    extra = extra[:limit]
    return [*changed[: limit - len(extra)], *extra]


def _sample_key(row: dict[str, Any], model: str, keys: list[str], visible: Visible) -> str:
    """The key of a sample row, with the parts that hold personal data hidden."""
    shown = [visible(model, k) for k in keys]
    parts = str(row.get("key")).split(" · ")
    if len(parts) != len(keys):  # a value holds the separator itself: show all of it or nothing
        return _value(row.get("key")) if all(shown) else "_verborgen_"
    # A null in the key arrives as the text "None".
    return " · ".join(_value(None if v == "None" else v) if ok else "_verborgen_" for v, ok in zip(parts, shown))


def _sample_cell(row: dict[str, Any], column: str) -> str:
    cell = (row.get("cells") or {}).get(column)
    if cell is None:
        return "·"
    if row["kind"] == "changed":
        return _pair(cell.get("old"), cell.get("new"))
    return _value(cell.get("new" if row["kind"] == "added" else "old"))


def _sample_rows(m: dict[str, Any], visible: Visible, limit: int, max_columns: int) -> list[str]:
    """Whole rows next to each other, as on the impact page: which changes belong together."""
    keys = [k.strip() for k in (m.get("key") or "").split(",") if k.strip()]
    changed = [c["name"] for c in _changes(m) if c["status"] == "changed" and c.get("changed_rows")]
    columns = [c for c in changed if visible(m["model"], c)][:max_columns]
    rows = _pick_rows(m, columns, limit)
    if rows and not any(r["kind"] == "changed" for r in rows):
        columns = [c for c in rows[0].get("cells") or {} if visible(m["model"], c)][:max_columns]
    if not rows or not columns:
        return []
    mark = {"changed": "", "added": "➕ ", "removed": "➖ "}
    head = [" · ".join(f"`{k}`" for k in keys) or "Rij", *(f"`{c}`" for c in columns)]
    lines = [f"| {' | '.join(head)} |", "|" + "---|" * len(head)]
    for i, r in enumerate(rows, 1):
        key = _sample_key(r, m["model"], keys, visible) if keys else str(i)
        lines.append(f"| {' | '.join([mark[r['kind']] + key, *(_sample_cell(r, c) for c in columns)])} |")
    counts = [f"{sum(r['kind'] == kind for r in rows)} van {_n(m.get(field))} {word}"
              for kind, field, word in (("changed", "rows_changed", "gewijzigd"), ("added", "rows_added", "nieuw ➕"),
                                        ("removed", "rows_removed", "weg ➖"))
              if any(r["kind"] == kind for r in rows)]
    return [f"**Voorbeeldrijen** ({', '.join(counts)}; · = gelijk)", "", *lines, ""]


def _ancestors(edges: list[dict[str, str]]) -> Callable[[str], set[str]]:
    parents: dict[str, set[str]] = defaultdict(set)
    for e in edges:
        parents[e["to"]].add(e["from"])

    def up(model: str) -> set[str]:
        seen: set[str] = set()
        todo = [model]
        while todo:
            for p in parents[todo.pop()] - seen:
                seen.add(p)
                todo.append(p)
        return seen

    return up


def group_models(payload: dict[str, Any], own: set[str], other: set[str]) -> Groups:
    """Sort the compared models by where their difference comes from.

    ``own`` changed by the PR; ``down`` below only those; ``mix`` below those and below a model
    that differs for another reason; ``other`` not below any model of the PR; ``noise`` below the
    PR, but its parents kept their data; ``same``; ``counts_only`` no key and equal row counts;
    ``dups_known`` equal apart from duplicate keys prod has too; ``not_built``; ``failed``.
    """
    up = _ancestors(payload.get("model_edges") or [])
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    compared = payload["datadiff"].get("models") or []
    other_differs = {m["model"] for m in compared if m["model"] in other and _differs(m)}
    for m in compared:
        name, above = m["model"], up(m["model"])
        if m["status"] == "error":
            key = "not_built" if _NOT_BUILT in (m.get("error") or "") else "failed"
        elif m["status"] == "identical" and not m.get("dup_keys"):
            key = "same"
        elif _dups_known(m):
            key = "dups_known"
        elif _counts_equal(m):
            key = "counts_only"
        elif name in own:
            key = "own"
        elif name in other or not above & own:
            key = "other"
        elif above & other_differs:
            key = "mix"
        else:
            key = "noise" if m.get("cause") == "not_pr" else "down"
        groups[key].append(m)
    for models in groups.values():
        models.sort(key=lambda m: (-sum(m.get(k) or 0 for k in ("rows_changed", "rows_added", "rows_removed")), m["model"]))
    return groups


def _day(iso: str | None) -> str:
    match = re.match(r"\d{4}-(\d{2})-(\d{2})", iso or "")
    return f"{match[2]}-{match[1]}" if match else "?"


def _names(models: list[Any]) -> str:
    return ", ".join(f"`{n}`" for n in sorted(m["model"] if isinstance(m, dict) else m for m in models))


def _listed(models: list[Any], max_rows: int | None, marked: set[str] = frozenset()) -> str:
    """Model names as one line, the sampled ones marked ¹, cut at ``max_rows``."""
    names = sorted(m["model"] if isinstance(m, dict) else m for m in models)
    shown = names if max_rows is None else names[:max_rows]
    text = ", ".join(f"`{n}`" + (" ¹" if n in marked else "") for n in shown)
    return text if len(shown) == len(names) else f"{text} en {len(names) - len(shown)} meer"


def _head(payload: dict[str, Any], changed_files: set[str], page_url: str | None) -> list[str]:
    """Title, link to the impact page, and the models that were removed or switched off."""
    commit = f" · commit `{payload['commit_sha']}`" if payload.get("commit_sha") else ""
    link = (f"**[Open de impactpagina]({page_url})** voor voorbeeldrijen en SQL (Microsoft-login)" if page_url
            else "De impactpagina is in deze run niet uitgerold")
    lines = ["### 🔍 Impact op de data", "", link + commit, ""]
    removed = payload.get("removed_models") or []
    # Switched off can be done in YAML, and an older payload has no path: both count as the PR's.
    foreign = [r["name"] for r in removed
               if r.get("path") and not r.get("now_disabled") and not _in_pr(r["path"], changed_files)]
    gone = [r["name"] for r in removed if r["name"] not in foreign]
    if gone:
        lines += [f"**Verwijderd of uitgezet:** {_names(gone)}", ""]
    if foreign:
        lines += [f"Verwijderd of uitgezet, niet in deze PR (de vergelijkingsbasis kent ze nog): {_names(foreign)}", ""]
    return lines


def _summary(own: set[str], g: Groups) -> list[str]:
    """How many models the PR changes and how many of them differ."""
    if not own:
        return ["**Deze PR wijzigt zelf geen modelbestanden.**", ""]
    same = sum(m["model"] in own for m in g["same"])
    missed = sum(m["model"] in own for m in g["not_built"] + g["failed"])
    counted = sum(m["model"] in own for m in g["counts_only"])
    unique = sum(m["model"] in own for m in g["dups_known"])
    text = (f"**Deze PR wijzigt {_count(len(own), 'model', 'modellen')}:** {len(g['own'])} met verschil, "
            f"{same} gelijk, {missed} niet vergeleken"
            + (f", {counted} alleen op rijaantal vergeleken" if counted else "")
            + (f", {unique} gelijk op unieke sleutels" if unique else "") + ".")
    below = len(g["down"]) + len(g["mix"])
    if below:
        text += f" Daaronder {_count(below, 'tabel', 'tabellen')} met verschil."
    return [text, ""]


def _warnings(payload: dict[str, Any], other: set[str]) -> list[str]:
    """What can make a difference look like the PR's: a partial build, or a base that is not main."""
    lines: list[str] = []
    sample = payload.get("ci_sample") or {}
    if is_partial(payload):
        period = f" van {_day(sample.get('start'))} t/m {_day(sample.get('end'))}" if sample else ""
        lines += [f"> De CI-build bevat maar een deel van de data{period}. Vergeleken zijn de rijen die prod en de build "
                  "allebei hebben. Totalen en ja/nee-vlaggen over een langere periode kunnen daardoor verschillen zonder "
                  "dat de PR dat doet.", ""]
    stale = sum(m["model"] in other and _differs(m) for m in payload["datadiff"].get("models") or [])
    if stale:
        lines += [f"> ⚠️ **De vergelijkingsbasis is niet gelijk aan main.** {_count(stale, 'model verschilt', 'modellen verschillen')} "
                  "terwijl het bestand niet in deze PR is gewijzigd, meestal door gemergede wijzigingen die nog niet op prod "
                  "staan. Zulke verschillen kunnen ook in de tabellen van deze PR meetellen.", ""]
    return lines


def _cut(models: list[dict[str, Any]], max_rows: int | None) -> tuple[list[dict[str, Any]], list[str]]:
    if max_rows is None or len(models) <= max_rows:
        return models, []
    return models[:max_rows], [f"_… en {len(models) - max_rows} meer op de impactpagina._", ""]


def _own_section(models: list[dict[str, Any]], partial: bool, visible: Visible, detail: int,
                 max_rows: int | None) -> list[str]:
    """The PR's own models, open, with their values folded below the table."""
    if not models:
        return []
    shown, more = _cut(models, max_rows)
    lines = [*_table(shown, partial, 4), *more]
    for m in shown if detail >= 1 else []:
        values = _values(m, visible, 8) + _sample_rows(m, visible, 5, 8)
        if values:
            lines += _fold(f"Waarden: <code>{m['model']}</code>", values)
    return lines


def _folded_sections(g: Groups, partial: bool, visible: Visible, detail: int, max_rows: int | None) -> list[str]:
    """The other differences, one fold per reason."""
    lines: list[str] = []
    for key, title, intro in (
        ("down", "Doorwerking", "Deze tabellen lezen uit een model dat deze PR wijzigt."),
        ("mix", "Doorwerking, mogelijk ook door andere wijzigingen",
         "Deze tabellen lezen uit een model van deze PR én uit een model dat om een andere reden verschilt."),
        ("noise", "Verschil zonder gewijzigde bron",
         "Geen bovenliggende tabel is door deze PR veranderd; het verschil komt niet uit deze PR."),
        ("other", "Niet van deze PR", "Modellen waarvan het bestand niet in deze PR is gewijzigd, en tabellen die alleen daaruit lezen."),
    ):
        if not g[key]:
            continue
        shown, more = _cut(g[key], max_rows)
        body = [intro, "", *_table(shown, partial, 3), *more]
        for m in shown if detail >= 2 else []:
            values = _values(m, visible, 4) + _sample_rows(m, visible, 2, 4)
            if values:
                body += [f"**`{m['model']}`**", "", *values]
        lines += _fold(f"<b>{title}: {_count(len(g[key]), 'tabel', 'tabellen')}</b>", body)
    return lines


def _rest(g: Groups, skipped: list[Any], partial: bool, max_rows: int | None) -> list[str]:
    """The tables without a difference and those that were not compared, by name only."""
    sampled_same = {m["model"] for m in g["same"] + g["dups_known"] if m.get("sampled")}
    counts = "geen extra rijen in de PR" if partial else "aantallen gelijk"
    rest = [f"- **{title} ({len(models)}):** {_listed(models, max_rows, sampled_same)}" for title, models in (
        ("Niet gebouwd in de CI", g["not_built"]),
        ("Vergelijking mislukt", g["failed"]),
        ("Gelijk aan prod", g["same"]),
        ("Gelijk op unieke sleutels; dubbele sleutels, die prod ook heeft, zijn niet vergeleken", g["dups_known"]),
        (f"Alleen rijaantallen vergeleken (geen sleutel), {counts}", g["counts_only"]),
        ("Overgeslagen, bron onveranderd", skipped),
    ) if models]
    return _fold("<b>Niet vergeleken of gelijk</b>", rest) if rest else []


def _footnotes(g: Groups) -> list[str]:
    """The notes for the marks ¹ to ⁴ (⁵ is added by ``_render``), also when the marked table itself was cut from the comment."""
    differing = [m for k in ("own", "down", "mix", "noise", "other") for m in g[k]]
    notes = []
    rates = sorted({m["sampled"]["keep_one_in"] for m in differing + g["same"] + g["dups_known"] if m.get("sampled")})
    if rates:
        notes.append(f"¹ Steekproef: 1 op de {'/'.join(map(str, rates))} sleutels.")
    if any(m.get("matched_by") == "row" and m["status"] != "no_key" for m in differing):
        notes.append("² Geen bruikbare sleutel: een gewijzigde rij telt als nieuwe rij.")
    if any(m["status"] == "no_key" for m in differing):
        notes.append("³ Geen bruikbare sleutel: alleen rijaantallen vergeleken.")
    if any(m.get("dup_keys") for m in differing):
        notes.append("⁴ Sleutels die meer dan eens voorkomen zijn niet vergeleken.")
    return [f"<sub>{' '.join(notes)}</sub>", ""] if notes else []


def _render(payload: dict[str, Any], changed_files: set[str], page_url: str | None,
            visible: Visible, detail: int, max_rows: int | None) -> str:
    """``detail``: 2 = values everywhere, 1 = only for the PR's own models, 0 = none."""
    dd = payload.get("datadiff") or {}
    lines = _head(payload, changed_files, page_url)
    if not dd.get("enabled"):
        return "\n".join([*lines, "De datavergelijking is in deze run niet gelukt; zie het log van de CI-run.", ""])

    modified = set(payload.get("modified") or [])
    path = {m["name"]: m.get("path") for m in payload.get("models") or []}
    own = {m for m in modified if _in_pr(path.get(m), changed_files)}
    other = modified - own
    g = group_models(payload, own, other)
    partial = is_partial(payload)
    tables = [*_own_section(g["own"], partial, visible, detail, max_rows),
              *_folded_sections(g, partial, visible, detail, max_rows)]
    totals = ["<sub>⁵ Totaal van alle vergeleken rijen, ook de ongewijzigde.</sub>", ""]
    return "\n".join([
        *lines,
        *_summary(own, g),
        *_warnings(payload, other),
        *tables,
        *_rest(g, dd.get("skipped") or [], partial, max_rows),
        *_footnotes(g),
        *(totals if any(" ⁵ |" in line for line in tables) else []),
    ])


def build_comment(payload: dict[str, Any], *, changed_files: set[str], page_url: str | None = None,
                  cfg: dict[str, Any] | None = None, max_chars: int = MAX_CHARS) -> str:
    """The comment, with less detail when it would pass ``max_chars``."""
    payload = triage(copy.deepcopy(payload))
    visible = value_filter(payload, load_config() if cfg is None else cfg)
    text = ""
    for detail, max_rows in ((2, None), (1, None), (0, None), (0, 25), (0, 5)):
        text = _render(payload, changed_files, page_url, visible, detail, max_rows)
        if len(text) <= max_chars:
            return text
    return _hard_cut(text, max_chars)


def _hard_cut(text: str, max_chars: int) -> str:
    """Last resort: keep whole lines and close a fold that was cut open (folds do not nest)."""
    note, close = "\n\n_Ingekort; zie de impactpagina._\n", "\n\n</details>"
    text = text[: max_chars - len(note) - len(close)].rsplit("\n", 1)[0]
    if text.count("<details>") > text.count("</details>"):
        text += close
    return text + note


def main() -> int:
    parser = argparse.ArgumentParser(description="Write the data diff of a PR as a GitHub comment body")
    parser.add_argument("--input", type=Path, required=True, help="ci_impact.json")
    parser.add_argument("--changed-files", type=Path, required=True,
                        help="Text file with the paths the PR changes, one per line (repo-relative)")
    parser.add_argument("--page-url", default=None, help="Impact page of this run; leave out when it was not deployed")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    files = {line.strip() for line in args.changed_files.read_text().splitlines() if line.strip()}
    if not files:
        print("No changed files given: cannot tell which models are the PR's own.", file=sys.stderr)
        return 1
    text = build_comment(json.loads(args.input.read_text()), changed_files=files, page_url=args.page_url or None)
    args.output.write_text(text)
    print(f"Wrote {args.output} ({len(text)} characters)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
