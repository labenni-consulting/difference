#!/usr/bin/env python3
"""Enrich ``datadiff`` models in ``ci_impact.json`` with Dutch AI summaries.

Generates per-model general summaries (``m["ai_summary"]``) and per-column change
explanations (``c["ai_explanation"]``) via read-only/tool-free ``claude -p`` calls.
Fail-soft by design: missing CLI, expired auth, or timeouts leave the rest of the
impact report intact and record the skip reason under ``datadiff["ai_summary"]``.

Row values from prod stay out of the prompt by default: the model sees column names,
row counts and column profiles (counts, nulls, distinct), never sample rows, sums,
minimums, maximums or the old/new values of a change. Set ``ai_send_sample_values: true`` in ``pr_impact_config.yml`` to
send sample rows, value transitions and profile sums/ranges; columns marked ``meta.pii`` in the dbt manifest
are then masked, and without a readable manifest no values are sent at all.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
from typing import Any
from collections.abc import Callable

from .manifest import pii_columns
from .payload import load_config

MAX_MODELS_PER_BATCH = 4
MAX_HOT_COLS_PER_BATCH = 28
MAX_DIFF_CHARS = 3500
MAX_DOC_CHARS = 1000
MAX_EXPR_CHARS = 320
MAX_SAMPLE_ROWS = 5
MAX_SAMPLE_CELLS = 6
DEFAULT_TIMEOUT_SECS = 120
DEFAULT_MODEL = "sonnet"
PII_MASK = "<pii>"
ROOT = Path(os.environ.get("CI_IMPACT_ROOT") or Path.cwd())

_SECRET_ENV_VARS = frozenset({
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "PGPASSWORD",
    "DBT_PASSWORD_PRD",
    "DBT_PASSWORD_DEPLOY",
})
_DEFAULT_TOKEN_FILE = "/home/azadmin/.claude-rc-secrets/claude-code-oauth-token"

RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["models"],
    "properties": {
        "models": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["model", "summary", "columns_summary", "rows_summary", "code_summary", "lineage_summary", "columns"],
                "properties": {
                    "model": {"type": "string"},
                    "summary": {"type": "string"},
                    "columns_summary": {"type": "string"},
                    "rows_summary": {"type": "string"},
                    "code_summary": {"type": "string"},
                    "lineage_summary": {"type": "string"},
                    "columns": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["name", "explanation"],
                            "properties": {
                                "name": {"type": "string"},
                                "explanation": {"type": "string"},
                            },
                        },
                    },
                },
            },
        },
    },
}

SYSTEM_PROMPT = """Je bent een senior analytics engineer bij Van Tilburg (mode- en retail-datawarehouse in dbt op PostgreSQL).
Je verklaart data-verschillen tussen productie (`prod`) en de PR-/ontwikkelbuild (`build`) op de CI-impactpagina.

Regels voor je antwoord:
1. Schrijf in helder, ter zake doend zakelijk Nederlands. Gebruik gewone retailtermen (weborder, retour, artikelserie, voorraad, factuur, klantnummer) zonder betutteling en zonder vage opvulzinnen.
2. Zet model- en kolomnamen altijd tussen enkele backticks, bijv. `customer_no` of `dim_theme`.
3. `summary` (algemene samenvatting per model, 2 tot maximaal 4 korte zinnen):
   - Leg eerst uit **waarom** de cijfers verschuiven en **wat** dat inhoudelijk betekent; herhaal niet droog elk getal uit de KPI-tegels.
   - Maak scherp onderscheid tussen drie oorzaken (of een combinatie):
     a) **Logica- of schemawijziging in dit PR**: `sql_diff` toont gewijzigde SQL, filters, formules of joins; benoem concreet wat er in de query veranderde.
     b) **Doorwerking vanuit een bovenliggend model**: `origin = "inherited"` via `inherited_from` en `caused_by`; benoem hoe die bovenliggende wijziging op het korrelniveau van dit model uitwerkt.
     c) **Bronverloop / tijdsverschil tussen prod en build**: als `sql_diff` leeg is (of enkel commentaar raakt), of een draaitijdstip op alle rijen verspringt, óf wanneer `prod` nieuwere orders/leveringen/retouren heeft die in een oudere persoonlijke build nog ontbreken (bijv. duizenden 'verwijderde' rijen en aantallen zoals `qty_shipped` / `qty_returned` die van `1+` naar `0` gaan of statussen die van afgerond naar openstaand lijken terug te vallen terwijl `built` onbekend is of ver uit elkaar ligt). Benoem dit expliciet als waarschijnlijk tijdsverschil tussen prod en de build.
4. `columns` (uitleg per gewijzigde, nieuwe of verwijderde kolom):
   - Lever voor **elke** kolom in `hot_columns` van het model precies één item met exact dezelfde `name`.
   - `explanation`: precies 1 bondige zin (max. ~25 woorden) die verklaart waarom deze kolom verandert en wat de waardeverschuiving (`transitions` / `profile` / `code`, voor zover aanwezig) inhoudelijk betekent.
   - Ontbreken `transitions` of `sample_rows`, of staat er `<pii>`, verzin dan geen waarden: verklaar op basis van aantallen, `profile` (standaard alleen aantallen, nulls en distinct; som, gemiddelde en bereik alleen voor zover aanwezig), `code` en `sql_diff`.
   - Als `hot_columns` leeg is, geef `"columns": []`.
5. `columns_summary` (1 tot 2 bondige zinnen voor de sectie **Columns**):
   - Leg uit wat er op kolomniveau gebeurt: welke kolommen zijn toegevoegd/verwijderd/gewijzigd, óf dat alle inhoudelijke kolommen gelijk blijven op het koppelveld (`key`) en welke kolommen eventueel worden genegeerd (`ignored_columns`).
6. `rows_summary` (1 tot 2 bondige zinnen voor de sectie **Rows**):
   - Verklaar concreet wat de `changed`, `added` en/of `removed` rijen (of de nieuwe rijen bij `status = "new"`) inhoudelijk voorstellen op basis van `rows`, `sql_diff` en (indien aanwezig) `sample_rows`.
   - Bij `matched_by = "row"` heeft het model geen sleutel: een rij met één gewijzigde waarde telt als één toegevoegde en één verwijderde rij. Noem `added`/`removed` dan niet zonder meer nieuwe of verwijderde rijen.
7. `code_summary` (1 tot 2 bondige zinnen voor de sectie **Code behind this diff**):
   - Leg uit wat de SQL-wijziging in `sql_diff` concreet doet (of bij `origin = "inherited"` dat de SQL van dit model zelf ongewijzigd is).
8. `lineage_summary` (1 tot 2 bondige zinnen voor de sectie **Column lineage**):
   - Als er kolommen zijn toegevoegd of verwijderd (`status = "added"`/`"removed"` in `hot_columns`), leg uit uit welke brontabellen/expressies ze komen of waarom ze verdwijnen; anders geef een lege string `""`."""


def needs_ai_summary(m: dict[str, Any]) -> bool:
    """True when a datadiff model entry has changes worth explaining."""
    status = m.get("status")
    if status in ("changed", "new"):
        return True
    if status == "no_key":
        hot = any(
            c.get("status") in ("changed", "added", "removed")
            for c in m.get("columns") or []
        )
        return bool(
            hot
            or m.get("origin") == "own"
            or m.get("rows_prod") != m.get("rows_ci")
        )
    if status == "identical" and m.get("dup_keys"):
        return True
    return False


def extract_sql_header(sql: str | None) -> str | None:
    """Extract the leading SQL `--` header block that documents model grain and columns."""
    if not sql:
        return None
    lines: list[str] = []
    for raw in sql.splitlines():
        stripped = raw.strip()
        if not stripped:
            if lines:
                lines.append("")
            continue
        if stripped.startswith("--"):
            if re.match(r"^--\s*fmt:\s*(?:on|off)\b", stripped):
                continue
            lines.append(re.sub(r"^--\s?", "", stripped))
            if sum(len(x) + 1 for x in lines) >= MAX_DOC_CHARS:
                break
            continue
        if stripped.startswith("{{") and "config" in stripped:
            continue
        break
    text = "\n".join(lines).strip()
    return text[:MAX_DOC_CHARS] if text else None


def _round_profile_side(side: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(side, dict):
        return None
    out: dict[str, Any] = {}
    for k, v in side.items():
        out[k] = round(v, 4) if isinstance(v, float) else v
    return out


def _compact_profile(profile: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(profile, dict):
        return None
    prod = _round_profile_side(profile.get("prod"))
    ci = _round_profile_side(profile.get("ci"))
    return {"prod": prod, "ci": ci} if prod or ci else None


def _mask_cells(cells: dict[str, Any], pii: set[str]) -> dict[str, Any]:
    return {c: (PII_MASK if c.lower() in pii else v) for c, v in cells.items()}


def _is_pii(name: str, pii: set[str] | None) -> bool:
    return pii is None or name.lower() in pii


def _pick_sample_rows(
    rows: list[dict[str, Any]], pii: set[str], key_is_pii: bool,
) -> list[dict[str, Any]]:
    picked: list[dict[str, Any]] = []
    quotas = {"changed": 3, "added": 1, "removed": 1}
    seen = {"changed": 0, "added": 0, "removed": 0}
    for r in rows:
        kind = str(r.get("kind") or "")
        if seen.get(kind, 0) >= quotas.get(kind, 0):
            continue
        seen[kind] = seen.get(kind, 0) + 1
        cells = _mask_cells(dict(list((r.get("cells") or {}).items())[:MAX_SAMPLE_CELLS]), pii)
        key = PII_MASK if key_is_pii else r.get("key")
        picked.append({"key": key, "kind": kind, "cells": cells})
        if len(picked) >= MAX_SAMPLE_ROWS:
            break
    return picked


# Profile keys that carry real prod values (min, max, sum, average); with one row they are that row.
_PROFILE_VALUE_KEYS = ("mn", "mx", "sm", "av")


def _distill_hot_column(c: dict[str, Any], *, send_values: bool, pii: set[str] | None) -> dict[str, Any]:
    """Build a compact digest for one changed/added/removed column.

    Old/new values and the value-bearing profile keys (min, max, sum, average) only go
    along when ``send_values`` is set and the column is not PII; otherwise only the row
    count per transition and the profile counts (n, nulls, distinct) are kept.
    """
    tp, tc = c.get("type_prod"), c.get("type_ci")
    col_type = f"{tp} -> {tc}" if tp and tc and tp != tc else (tc or tp)
    entry: dict[str, Any] = {"name": c["name"], "status": c["status"], "type": col_type}
    for key in ("changed_rows", "pct_same", "to_empty", "caused_by"):
        val = c.get(key)
        if val is not None and val != 0 and val != []:
            entry[key] = val
    if c.get("code"):
        cc = c["code"]
        entry["code"] = {
            "kind": cc.get("kind"),
            "sources": cc.get("sources") or [],
            "expression": (cc.get("expression") or "")[:MAX_EXPR_CHARS] or None,
        }
    if c.get("transitions"):
        top = c["transitions"][:5]
        if send_values and not _is_pii(c["name"], pii):
            entry["transitions"] = top
        else:
            entry["transition_rows"] = [t.get("rows") for t in top]
    prof = _compact_profile(c.get("profile"))
    if prof and not (send_values and not _is_pii(c["name"], pii)):
        prof = {side: {k: v for k, v in (p or {}).items() if k not in _PROFILE_VALUE_KEYS} or None
                for side, p in prof.items()}
    if prof:
        entry["profile"] = prof
    return entry


def distill_model_for_ai(
    m: dict[str, Any],
    payload_model: dict[str, Any] | None = None,
    *,
    send_values: bool = False,
    pii: set[str] | None = None,
) -> dict[str, Any]:
    """Build a compact, token-efficient JSON digest of one model's data diff.

    ``pii`` holds the lower-cased PII column names; ``None`` marks the whole model as
    personal data, which sends no values for it even when ``send_values`` is set.
    """
    if pii is None:
        send_values = False
    code = m.get("code") or {}
    sql_diff = code.get("sql_diff") or (payload_model or {}).get("sql_diff")
    cols = m.get("columns") or []
    same_count = sum(1 for c in cols if c.get("status") == "same")
    ignored_cols = [
        {"name": c["name"], "reason": str(c.get("reason") or "")}
        for c in cols if c.get("status") == "ignored"
    ]
    hot_cols = [
        _distill_hot_column(c, send_values=send_values, pii=pii)
        for c in cols if c.get("status") in ("changed", "added", "removed")
    ]

    out: dict[str, Any] = {
        "model": m["model"],
        "path": code.get("path") or (payload_model or {}).get("path"),
        "status": m.get("status"),
        "origin": m.get("origin"),
        "inherited_from": m.get("inherited_from") or [],
        "key": m.get("key"),
        # "row": no key, rows matched on all values — a row with one changed value counts
        # as one added and one removed, so +N/-N are not necessarily real inserts/deletes.
        "matched_by": m.get("matched_by") or ("key" if m.get("key") else None),
        "built": m.get("built") or "unknown",
        "rows": {
            "prod": m.get("rows_prod"),
            "build": m.get("rows_ci"),
            "same": m.get("rows_same"),
            "changed": m.get("rows_changed"),
            "added": m.get("rows_added"),
            "removed": m.get("rows_removed"),
        },
        "sql_diff": sql_diff[:MAX_DIFF_CHARS] if sql_diff else None,
        "unchanged_columns_count": same_count,
        "hot_columns": hot_cols,
    }
    doc = extract_sql_header(code.get("sql"))
    if doc:
        out["doc_header"] = doc
    if m.get("sampled"):
        out["sampled"] = m["sampled"]
    if m.get("dup_keys"):
        out["dup_keys"] = m["dup_keys"]
    if ignored_cols:
        out["ignored_columns"] = ignored_cols
    if send_values and pii is not None:
        key_is_pii = any(k.strip().lower() in pii for k in str(m.get("key") or "").split(","))
        samples = _pick_sample_rows(m.get("rows") or [], pii, key_is_pii)
        if samples:
            out["sample_rows"] = samples
    return out


def _pr_root_context(models: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Compact summary of directly modified models so downstream batches know the PR root cause."""
    roots: list[dict[str, Any]] = []
    for m in models:
        if m.get("origin") not in ("own", "new"):
            continue
        cols = m.get("columns") or []
        roots.append({
            "model": m["model"],
            "origin": m.get("origin"),
            "status": m.get("status"),
            "has_sql_diff": bool((m.get("code") or {}).get("sql_diff")),
            "added_columns": [c["name"] for c in cols if c.get("status") == "added"][:10],
            "removed_columns": [c["name"] for c in cols if c.get("status") == "removed"][:10],
            "changed_columns": [c["name"] for c in cols if c.get("status") == "changed"][:10],
            "rows_changed": m.get("rows_changed"),
            "rows_added": m.get("rows_added"),
            "rows_removed": m.get("rows_removed"),
        })
    return roots


def batch_models(distilled: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Group distilled models into bounded batches for fast, reliable structured output."""
    batches: list[list[dict[str, Any]]] = []
    cur: list[dict[str, Any]] = []
    cur_cols = 0
    for d in distilled:
        ncols = len(d.get("hot_columns") or [])
        if cur and (
            len(cur) >= MAX_MODELS_PER_BATCH
            or cur_cols + ncols > MAX_HOT_COLS_PER_BATCH
        ):
            batches.append(cur)
            cur = []
            cur_cols = 0
        cur.append(d)
        cur_cols += ncols
    if cur:
        batches.append(cur)
    return batches


def build_batch_prompt(
    batch: list[dict[str, Any]],
    pr_roots: list[dict[str, Any]],
) -> str:
    body = {
        "pr_modified_models_overview": pr_roots,
        "models_to_explain": batch,
    }
    return (
        "Analyseer onderstaande dbt data-diff feiten (prod vs build) en geef voor elk model "
        "in `models_to_explain` een Nederlandse `summary` en voor elke kolom in `hot_columns` "
        "een Nederlandse `explanation`.\n\n"
        + json.dumps(body, ensure_ascii=False, default=str)
    )


def _sanitized_claude_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _SECRET_ENV_VARS}
    if not env.get("CLAUDE_CODE_OAUTH_TOKEN"):
        token_file = Path(env.get("CLAUDE_TOKEN_FILE") or _DEFAULT_TOKEN_FILE)
        try:
            if token_file.is_file() and os.access(token_file, os.R_OK):
                tok = token_file.read_text(encoding="utf-8").strip()
                if tok:
                    env["CLAUDE_CODE_OAUTH_TOKEN"] = tok
        except OSError:
            pass
    return env


def _parse_claude_stdout(stdout: str) -> dict[str, Any]:
    outer = json.loads(stdout)
    if isinstance(outer, dict):
        if isinstance(outer.get("structured_output"), dict):
            return outer["structured_output"]
        if outer.get("is_error"):
            raise RuntimeError(str(outer.get("result") or "claude returned error"))
        res = outer.get("result")
        if isinstance(res, dict):
            return res
        if isinstance(res, str) and res.strip():
            cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", res.strip())
            parsed = json.loads(cleaned)
            if isinstance(parsed, dict):
                return parsed
        if isinstance(outer.get("models"), list):
            return outer
    raise ValueError("claude output did not contain structured `models` JSON")


def run_claude_batch(
    prompt: str,
    *,
    model: str = DEFAULT_MODEL,
    timeout_secs: int = DEFAULT_TIMEOUT_SECS,
) -> dict[str, Any]:
    """Execute one tool-free ``claude -p`` structured-output call."""
    claude_bin = shutil.which("claude")
    if not claude_bin:
        raise FileNotFoundError("claude CLI not found on PATH")

    cmd = [
        claude_bin,
        "-p",
        prompt,
        "--system-prompt",
        SYSTEM_PROMPT,
        "--tools",
        "",
        "--setting-sources",
        "",
        "--no-session-persistence",
        "--output-format",
        "json",
        "--json-schema",
        json.dumps(RESPONSE_SCHEMA, separators=(",", ":")),
    ]
    if model:
        cmd.extend(["--model", model])

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=_sanitized_claude_env(),
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout_secs)
    except subprocess.TimeoutExpired as exc:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.communicate()
        raise TimeoutError(f"claude timed out after {timeout_secs}s") from exc

    if proc.returncode != 0:
        tail = (stderr or stdout or "").strip().splitlines()
        msg = tail[-1] if tail else f"exit code {proc.returncode}"
        raise RuntimeError(f"claude exited {proc.returncode}: {msg}")

    return _parse_claude_stdout(stdout)


def apply_ai_results(
    datadiff_models: list[dict[str, Any]],
    ai_models: list[dict[str, Any]],
) -> int:
    """Attach `ai_summary` and per-column `ai_explanation` onto `datadiff.models`."""
    by_name = {m["model"]: m for m in datadiff_models}
    applied = 0
    for item in ai_models:
        target = by_name.get(str(item.get("model") or ""))
        if not target:
            continue
        summary = str(item.get("summary") or "").strip()
        if summary:
            target["ai_summary"] = summary
            applied += 1
        cols_summary = str(item.get("columns_summary") or "").strip()
        if cols_summary:
            target["ai_columns_summary"] = cols_summary
        rows_summary = str(item.get("rows_summary") or "").strip()
        if rows_summary:
            target["ai_rows_summary"] = rows_summary
        code_summary = str(item.get("code_summary") or "").strip()
        if code_summary:
            target["ai_code_summary"] = code_summary
        lineage_summary = str(item.get("lineage_summary") or "").strip()
        if lineage_summary:
            target["ai_lineage_summary"] = lineage_summary
        col_map = {
            str(c.get("name") or ""): str(c.get("explanation") or "").strip()
            for c in (item.get("columns") or [])
            if c.get("name") and str(c.get("explanation") or "").strip()
        }
        for col in target.get("columns") or []:
            expl = col_map.get(col.get("name", ""))
            if expl:
                col["ai_explanation"] = expl
    return applied


def _execute_ai_batches(
    batches: list[list[dict[str, Any]]],
    pr_roots: list[dict[str, Any]],
    call_fn: Callable[[str], dict[str, Any]],
    max_workers: int,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Run AI summary batches in parallel and collect results plus per-batch errors."""
    collected: list[dict[str, Any]] = []
    errors: list[str] = []
    workers = max(1, min(max_workers, len(batches)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        fut_map = {
            pool.submit(call_fn, build_batch_prompt(b, pr_roots)): [x["model"] for x in b]
            for b in batches
        }
        for fut in as_completed(fut_map):
            names = fut_map[fut]
            try:
                res = fut.result()
                collected.extend(res.get("models") or [])
            except Exception as exc:  # noqa: BLE001 — fail-soft per batch
                errors.append(f"{','.join(names)}: {exc}")
    return collected, errors


def _ai_skip_reason(
    dd: Any, cfg: dict[str, Any], force: bool, runner: Callable[[str], dict[str, Any]] | None,
) -> str | None:
    if not isinstance(dd, dict) or not dd.get("enabled"):
        return "datadiff disabled"
    if not force and os.environ.get("CI_IMPACT_SKIP_AI"):
        return "skipped via CI_IMPACT_SKIP_AI"
    if not force and cfg.get("ai_summary_enabled") is False:
        return "disabled in pr_impact_config.yml"
    if runner is None and shutil.which("claude") is None:
        return "claude CLI not found"
    return None


def _carries_values(d: dict[str, Any]) -> bool:
    """True when a distilled model holds sample rows, transitions or value profile keys."""
    if d.get("sample_rows"):
        return True
    for h in d.get("hot_columns") or []:
        if h.get("transitions"):
            return True
        for side in (h.get("profile") or {}).values():
            if any(k in (side or {}) for k in _PROFILE_VALUE_KEYS):
                return True
    return False


def _sample_values_manifest(
    cfg: dict[str, Any], manifest_path: Path | None,
) -> tuple[dict[str, Any] | None, str]:
    """Manifest for PII masking when sample values are switched on, else ``None``.

    Fails closed: without a readable manifest there is no way to tell PII columns
    apart, so no row values are sent.
    """
    if cfg.get("ai_send_sample_values") is not True:
        return None, "off"
    path = manifest_path or ROOT / "target" / "manifest.json"
    try:
        manifest = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        return None, f"off: no readable manifest for PII masking ({exc.__class__.__name__})"
    if not isinstance(manifest, dict) or not isinstance(manifest.get("nodes"), dict):
        return None, "off: no readable manifest for PII masking"
    return manifest, "on (meta.pii masked)"


def enrich_payload_with_ai(
    payload: dict[str, Any],
    *,
    model: str | None = None,
    only_model: str | None = None,
    force: bool = False,
    max_workers: int = 3,
    timeout_secs: int = DEFAULT_TIMEOUT_SECS,
    runner: Callable[[str], dict[str, Any]] | None = None,
    manifest_path: Path | None = None,
) -> dict[str, Any]:
    """Generate Dutch AI summaries for changed models in ``payload["datadiff"]``."""
    dd = payload.get("datadiff")
    cfg = load_config()
    skip_reason = _ai_skip_reason(dd, cfg, force, runner)
    if skip_reason:
        meta = {"enabled": False, "reason": skip_reason}
        if isinstance(dd, dict):
            dd["ai_summary"] = meta
        return meta

    chosen_model = (
        model
        or os.environ.get("CI_IMPACT_AI_MODEL")
        or cfg.get("ai_summary_model")
        or DEFAULT_MODEL
    )

    dd_models: list[dict[str, Any]] = dd.get("models") or []
    payload_by_name = {m["name"]: m for m in (payload.get("models") or []) if "name" in m}
    targets = [
        m for m in dd_models
        if needs_ai_summary(m)
        and (not only_model or m.get("model") == only_model)
        and (force or not m.get("ai_summary"))
    ]
    already = sum(1 for m in dd_models if m.get("ai_summary"))
    if not targets:
        meta = {
            "enabled": True,
            "model": chosen_model,
            "models_summarized": already,
            "generated_at": datetime.now(timezone.utc).isoformat(),
        }
        dd["ai_summary"] = meta
        return meta

    pr_roots = _pr_root_context(dd_models)
    manifest, sample_values = _sample_values_manifest(cfg, manifest_path)
    distilled = [
        distill_model_for_ai(
            m,
            payload_by_name.get(m["model"]),
            send_values=manifest is not None,
            pii=pii_columns(manifest, m["model"]) if manifest is not None else set(),
        )
        for m in targets
    ]
    if manifest is not None and not any(_carries_values(d) for d in distilled):
        sample_values = "off: nothing to send after PII masking"
    call_fn: Callable[[str], dict[str, Any]] = runner or (
        lambda prompt: run_claude_batch(prompt, model=chosen_model, timeout_secs=timeout_secs)
    )
    collected, errors = _execute_ai_batches(batch_models(distilled), pr_roots, call_fn, max_workers)

    applied = apply_ai_results(dd_models, collected)
    total_summarized = sum(1 for m in dd_models if m.get("ai_summary"))
    if total_summarized == 0 and errors:
        meta = {"enabled": False, "reason": "; ".join(errors[:3])}
    else:
        meta = {
            "enabled": True,
            "model": chosen_model,
            "models_summarized": total_summarized,
            "newly_summarized": applied,
            "sample_values": sample_values,
            "generated_at": datetime.now(timezone.utc).isoformat(),
        }
        if errors:
            meta["warnings"] = errors
    dd["ai_summary"] = meta
    return meta


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True, help="ci_impact.json path")
    parser.add_argument("--in-place", action="store_true", help="Update --input in place")
    parser.add_argument("--output", type=Path, help="Output JSON path (when not --in-place)")
    parser.add_argument("--model", default=None, help="Claude model alias/name (default: sonnet)")
    parser.add_argument("--only-model", default=None, help="Only summarize a single dbt model")
    parser.add_argument("--force", action="store_true", help="Re-generate even if ai_summary exists")
    parser.add_argument("--max-workers", type=int, default=3, help="Parallel batch workers")
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_SECS, help="Timeout per batch (s)")
    parser.add_argument(
        "--manifest", type=Path, default=None,
        help="dbt manifest for meta.pii masking when ai_send_sample_values is on "
             "(default: target/manifest.json)",
    )
    args = parser.parse_args()

    if not args.input.exists():
        print(f"WARNING: {args.input} does not exist — skipping AI summary.", file=sys.stderr)
        return 0

    payload = json.loads(args.input.read_text())
    meta = enrich_payload_with_ai(
        payload,
        model=args.model,
        only_model=args.only_model,
        force=args.force,
        max_workers=args.max_workers,
        timeout_secs=args.timeout,
        manifest_path=args.manifest,
    )
    if meta.get("enabled"):
        print(
            f"AI summary: {meta.get('models_summarized', 0)} model(s) ready "
            f"(+{meta.get('newly_summarized', 0)} new, model={meta.get('model')})",
            file=sys.stderr,
        )
        for w in meta.get("warnings") or []:
            print(f"WARNING: AI batch failed — {w}", file=sys.stderr)
    else:
        print(f"AI summary skipped: {meta.get('reason')}", file=sys.stderr)

    out = args.input if args.in_place else args.output
    text = json.dumps(payload, indent=2, ensure_ascii=False, default=str)
    if out:
        out.write_text(text)
        print(f"Wrote {out}")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
