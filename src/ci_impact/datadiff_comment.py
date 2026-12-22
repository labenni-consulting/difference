"""Data diff of a PR as one GitHub comment (Dutch), built from ``ci_impact.json``.

The models the PR itself changes are shown open; what depends on them, and differences
that do not come from the PR, are folded with the reason. A comment sits outside the login
of the impact page and is mailed to subscribers, so it never holds personal data:

- values of a column are shown only when the payload says what is personal data (``pii``,
  from ``meta.pii: true`` in the dbt project) and neither this column name nor its model is
  in it; an older payload without ``pii`` gives counts only;
- names that look like personal data (``NAME_PII``) are hidden too, tagged or not;
- ``comment_allowed_columns`` in the config (name patterns) overrules both for a column, not
  for a model marked as a whole;
- sample rows and error texts are never used.
"""
from __future__ import annotations

import argparse
import copy
import json
import re
import sys
from collections import defaultdict
from fnmatch import fnmatch
from pathlib import Path
from typing import Any, Callable

from .payload import load_config
from .triage import triage

MAX_CHARS = 60_000  # GitHub refuses a comment above 65,536
MAX_CELL = 40
NAME_PII = re.compile(
    r"(^|_)(first_name|last_name|middle_name|surname|initials|e_?mails?|phone|mobile|fax|address|street|"
    r"house_no|post_?code|postal|birth|gender|salutation|iban|cashier|employee_(no|id|name)s?|contact|remark)(_|$)",
    re.I,
)
_NOT_BUILT = "no built table"
Visible = Callable[[str, str], bool]  # (model, column)


def _n(value: Any) -> str:
    return f"{value:,}".replace(",", ".") if isinstance(value, int) else "—"


def _count(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def _value(value: Any) -> str:
    if value is None:
        return "_leeg_"
    text = re.sub(r"\s+", " ", str(value)).strip().replace("`", "'").replace("|", "\\|")
    if not text:
        return "_lege tekst_"
    if len(text) > MAX_CELL:
        text = text[: MAX_CELL - 1].rstrip("\\") + "…"
    return f"`{text}`"


def _fold(title: str, body: list[str]) -> list[str]:
    return [f"<details><summary>{title}</summary>", "", *body, "", "</details>", ""]


def value_filter(payload: dict[str, Any], cfg: dict[str, Any]) -> Visible:
    """Which columns of a model may show values. See the module docstring."""
    allowed = [str(p) for p in cfg.get("comment_allowed_columns") or []]
    pii = payload.get("pii")

    def visible(model: str, column: str) -> bool:
        if pii is None or model in pii["models"]:
            return False
        if any(fnmatch(column.lower(), p.lower()) for p in allowed):
            return True
        return column.lower() not in pii["columns"] and not NAME_PII.search(column)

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


def _table(models: list[dict[str, Any]], partial: bool, max_columns: int) -> list[str]:
    gone_head, gone_rule = ("", "") if partial else (" Rijen weg |", "---|")
    lines = [
        f"| Tabel | Rijen gewijzigd | Rijen nieuw |{gone_head} Kolommen (rijen) |",
        f"|---|---|---|{gone_rule}---|",
    ]
    for m in models:
        both = (m.get("rows_same") or 0) + (m.get("rows_changed") or 0)
        if m["status"] == "new":
            changed = "nieuwe tabel"
        elif m["status"] == "no_key" or m.get("matched_by") == "row":
            changed = "— ²"
        else:
            changed = f"{_n(m.get('rows_changed') or 0)} van {_n(both)}"
            if m.get("rows_changed"):
                pct = 100 * m["rows_changed"] / both
                changed += " (<1%)" if pct < 1 else f" ({pct:.0f}%)"
        if m.get("sampled"):
            changed += " ¹"
        cols = _changes(m)
        names = ", ".join(_column(c) for c in cols[:max_columns]) or "—"
        if len(cols) > max_columns:
            names += f" en {len(cols) - max_columns} meer"
        gone = "" if partial else f" {_n(m.get('rows_removed') or 0)} |"
        lines.append(f"| `{m['model']}` | {changed} | {_n(m.get('rows_added') or 0)} |{gone} {names} |")
    return [*lines, ""]


def _values(m: dict[str, Any], visible: Visible, per_column: int, max_columns: int) -> list[str]:
    rows: list[str] = []
    for c in _changes(m)[:max_columns]:
        name = f"`{c['name']}`"
        if c["status"] == "removed":
            rows.append(f"| ➖ {name} | kolom vervalt | |")
            continue
        if c["status"] == "added":
            name = f"➕ {name}"
            shown = [(_value(v.get("value")), v.get("rows")) for v in c.get("values") or []]
        else:
            shown = [(f"{_value(t.get('old'))} → {_value(t.get('new'))}", t.get("rows"))
                     for t in c.get("transitions") or []]
        if c.get("type_changed"):
            rows.append(f"| {name} | type {c.get('type_prod')} → {c.get('type_ci')} | |")
        if shown and not visible(m["model"], c["name"]):
            rows.append(f"| {name} | _verborgen_ | |")
            continue
        rows += [f"| {name if i == 0 else ''} | {text} | {_n(n)} |" for i, (text, n) in enumerate(shown[:per_column])]
    return ["| Kolom | Prod → deze PR | Rijen |", "|---|---|---|", *rows, ""] if rows else []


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


def group_models(payload: dict[str, Any], own: set[str], other: set[str]) -> dict[str, list[dict[str, Any]]]:
    """Sort the compared models by where their difference comes from.

    ``own`` changed by the PR; ``down`` below only those; ``mix`` below those and below a model
    that differs for another reason; ``other`` not below any model of the PR; ``noise`` below the
    PR, but its parents kept their data; ``same``; ``not_built``; ``failed``.
    """
    up = _ancestors(payload.get("model_edges") or [])
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for m in payload["datadiff"].get("models") or []:
        name, above = m["model"], up(m["model"])
        if m["status"] == "error":
            key = "not_built" if _NOT_BUILT in (m.get("error") or "") else "failed"
        elif m["status"] == "identical":
            key = "same"
        elif name in own:
            key = "own"
        elif name in other or not above & own:
            key = "other"
        elif above & other:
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


def _render(payload: dict[str, Any], changed_files: set[str], page_url: str | None,
            visible: Visible, detail: int, max_rows: int | None) -> str:
    """``detail``: 2 = values everywhere, 1 = only for the PR's own models, 0 = none."""
    dd = payload.get("datadiff") or {}
    commit = f" · commit `{payload['commit_sha']}`" if payload.get("commit_sha") else ""
    link = (f"**[Open de impactpagina]({page_url})** voor voorbeeldrijen en SQL (Microsoft-login)" if page_url
            else "De impactpagina is in deze run niet uitgerold")
    lines = ["### 🔍 Impact op de data", "", link + commit, ""]
    removed = payload.get("removed_models") or []
    if removed:
        lines += [f"**Verwijderd of uitgezet:** {_names([r['name'] for r in removed])}", ""]
    modified = set(payload.get("modified") or [])
    if not dd.get("enabled"):
        return "\n".join([*lines, "De datavergelijking is in deze run niet gelukt; zie het log van de job `CI impact report`.", ""])

    path = {m["name"]: m.get("path") for m in payload.get("models") or []}
    own = {m for m in modified if path.get(m) in changed_files}
    other = modified - own
    g = group_models(payload, own, other)
    partial = bool(dd.get("ci_partial"))

    if own:
        same = sum(m["model"] in own for m in g["same"])
        missed = sum(m["model"] in own for m in g["not_built"] + g["failed"])
        text = (f"**Deze PR wijzigt {_count(len(own), 'model', 'modellen')}:** {len(g['own'])} met verschil, "
                f"{same} gelijk, {missed} niet vergeleken.")
        below = len(g["down"]) + len(g["mix"])
        if below:
            text += f" Daaronder {_count(below, 'tabel', 'tabellen')} met verschil."
        lines += [text, ""]
    else:
        lines += ["**Deze PR wijzigt zelf geen modelbestanden.**", ""]
    sample = payload.get("ci_sample") or {}
    if partial:
        period = f" van {_day(sample.get('start'))} t/m {_day(sample.get('end'))}" if sample else ""
        lines += [f"> De CI-build bevat maar een deel van de data{period}. Vergeleken zijn de rijen die prod en de build "
                  "allebei hebben. Totalen en ja/nee-vlaggen over een langere periode kunnen daardoor verschillen zonder "
                  "dat de PR dat doet.", ""]
    if other:
        lines += [f"> ⚠️ **De vergelijkingsbasis is niet gelijk aan main.** {_count(len(other), 'model verschilt', 'modellen verschillen')} "
                  "terwijl het bestand niet in deze PR is gewijzigd, meestal door gemergede wijzigingen die nog niet op prod "
                  "staan. Zulke verschillen kunnen ook in de tabellen van deze PR meetellen.", ""]

    def cut(models: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
        if max_rows is None or len(models) <= max_rows:
            return models, []
        return models[:max_rows], [f"_… en {len(models) - max_rows} meer op de impactpagina._", ""]

    if g["own"]:
        shown, more = cut(g["own"])
        lines += [*_table(shown, partial, 4), *more]
        for m in shown if detail >= 1 else []:
            values = _values(m, visible, 3, 8)
            if values:
                lines += _fold(f"Waarden: <code>{m['model']}</code>", values)

    for key, title, intro in (
        ("down", "Doorwerking", "Deze tabellen lezen uit een model dat deze PR wijzigt."),
        ("mix", "Doorwerking, mogelijk ook door andere wijzigingen",
         "Deze tabellen lezen uit een model van deze PR én uit een model dat om een andere reden verschilt."),
        ("noise", "Verschil zonder gewijzigde bron",
         "De bovenliggende tabellen hielden hun data; het verschil komt niet uit deze PR."),
        ("other", "Niet van deze PR", "Modellen waarvan het bestand niet in deze PR is gewijzigd, en tabellen die alleen daaruit lezen."),
    ):
        if not g[key]:
            continue
        shown, more = cut(g[key])
        body = [intro, "", *_table(shown, partial, 3), *more]
        for m in shown if detail >= 2 else []:
            values = _values(m, visible, 2, 4)
            if values:
                body += [f"**`{m['model']}`**", "", *values]
        lines += _fold(f"<b>{title}: {_count(len(g[key]), 'tabel', 'tabellen')}</b>", body)

    rest = [f"- **{title} ({len(models)}):** {_names(models)}" for title, models in (
        ("Niet gebouwd in de CI", g["not_built"]),
        ("Vergelijking mislukt", g["failed"]),
        ("Gelijk aan prod", g["same"]),
        ("Overgeslagen, bron onveranderd", dd.get("skipped") or []),
    ) if models]
    if rest:
        lines += _fold("<b>Niet vergeleken of gelijk</b>", rest)

    differing = [m for k in ("own", "down", "mix", "noise", "other") for m in g[k]]
    notes = []
    rates = sorted({m["sampled"]["keep_one_in"] for m in differing if m.get("sampled")})
    if rates:
        notes.append(f"¹ Steekproef: 1 op de {'/'.join(map(str, rates))} sleutels.")
    if any(m["status"] == "no_key" or m.get("matched_by") == "row" for m in differing):
        notes.append("² Geen bruikbare sleutel: een gewijzigde rij telt als nieuwe rij.")
    if notes:
        lines += [f"<sub>{' '.join(notes)}</sub>", ""]
    return "\n".join(lines)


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
    return text[:max_chars].rsplit("\n", 1)[0] + "\n\n_Ingekort; zie de impactpagina._\n"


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
