"""Unit tests for Dutch AI summary enrichment (scripts/ci/ci_impact/enrich_ai.py)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from ci_impact import enrich_ai as A


def _fresh_payload() -> dict:
    return {
        "models": [{"name": "dim_item", "path": "models/marts/core/dim_item.sql"}],
        "datadiff": {
            "enabled": True,
            "models": [
                {
                    "model": "dim_item",
                    "status": "changed",
                    "origin": "own",
                    "key": "item_no",
                    "rows_prod": 1200,
                    "rows_ci": 1203,
                    "rows_same": 1085,
                    "rows_changed": 103,
                    "rows_added": 15,
                    "rows_removed": 12,
                    "code": {"path": "models/marts/core/dim_item.sql", "sql_diff": "@@ -1 +1 @@\n+select 1"},
                    "columns": [
                        {"name": "item_no", "status": "key"},
                        {"name": "sku", "status": "same"},
                        {"name": "artikelgroep_name", "status": "changed", "changed_rows": 100, "pct_same": 91.5},
                    ],
                    "rows": [{"key": "3", "kind": "changed", "cells": {"artikelgroep_name": {"old": "Schoenen", "new": "Sneakers"}}}],
                },
                {"model": "mart_item_outlet", "status": "new", "origin": "new", "columns": [{"name": "item_no", "status": "added"}]},
                {"model": "fct_sales_line", "status": "changed", "origin": "inherited", "inherited_from": ["dim_item"], "columns": [{"name": "amt_net", "status": "changed", "changed_rows": 50}]},
                {"model": "agg_sales_daily_group", "status": "changed", "origin": "inherited", "inherited_from": ["fct_sales_line"], "columns": [{"name": "amt_net", "status": "changed", "changed_rows": 10}]},
                {"model": "exp_sales_feed", "status": "identical", "origin": "inherited", "columns": []},
            ],
            "skipped": [],
        },
    }


def test_extract_sql_header_keeps_doc_and_strips_fmt_directives():
    sql = (
        "{{ config(materialized='table') }}\n"
        "-- Feitentabel: één rij per weborder.\n"
        "-- fmt: off\n"
        "-- | Kolom | Betekenis |\n"
        "-- fmt: on\n"
        "with base as (select 1)\n"
        "-- trailing comment not part of header\n"
        "select * from base\n"
    )
    hdr = A.extract_sql_header(sql)
    assert hdr == "Feitentabel: één rij per weborder.\n| Kolom | Betekenis |"


def test_needs_ai_summary_filters_identical_and_not_built_models():
    assert A.needs_ai_summary({"status": "changed"}) is True
    assert A.needs_ai_summary({"status": "new"}) is True
    assert A.needs_ai_summary({"status": "identical"}) is False
    assert A.needs_ai_summary({"status": "identical", "dup_keys": {"prod": 2, "ci": 0}}) is True
    assert A.needs_ai_summary({"status": "error"}) is False
    assert A.needs_ai_summary({"status": "no_key", "rows_prod": 10, "rows_ci": 12}) is True
    assert A.needs_ai_summary({"status": "no_key", "rows_prod": 10, "rows_ci": 10, "columns": []}) is False


def test_batch_models_isolates_wide_models_and_packs_small_ones():
    small = [{"model": f"m_{i}", "hot_columns": [{"name": "c1"}, {"name": "c2"}]} for i in range(5)]
    wide = [{"model": "wide_exp", "hot_columns": [{"name": f"c_{i}"} for i in range(38)]}]
    batches = A.batch_models([small[0], wide[0], *small[1:]])
    assert [[x["model"] for x in b] for b in batches] == [
        ["m_0"],
        ["wide_exp"],
        ["m_1", "m_2", "m_3", "m_4"],
    ]


def test_parse_claude_stdout_handles_structured_output_and_fenced_result():
    expected = {"models": [{"model": "dim_item", "summary": "Kort.", "columns": []}]}
    assert A._parse_claude_stdout(json.dumps({"structured_output": expected})) == expected
    fenced = "```json\n" + json.dumps(expected) + "\n```"
    assert A._parse_claude_stdout(json.dumps({"result": fenced})) == expected
    with pytest.raises(RuntimeError, match="quota"):
        A._parse_claude_stdout(json.dumps({"is_error": True, "result": "quota exceeded"}))


def test_sanitized_env_strips_secrets_and_loads_token_file(monkeypatch, tmp_path: Path):
    tok = tmp_path / "oauth-token"
    tok.write_text("oauth-secret-123\n")
    monkeypatch.setenv("DBT_PASSWORD_PRD", "super-secret")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secret")
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    monkeypatch.setenv("CLAUDE_TOKEN_FILE", str(tok))

    env = A._sanitized_claude_env()
    assert "DBT_PASSWORD_PRD" not in env
    assert "GITHUB_TOKEN" not in env
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "oauth-secret-123"


def test_enrich_payload_populates_summaries_and_is_idempotent(monkeypatch):
    monkeypatch.delenv("CI_IMPACT_SKIP_AI", raising=False)
    payload = _fresh_payload()
    calls: list[str] = []

    def fake_runner(prompt: str) -> dict:
        calls.append(prompt)
        body = json.loads(prompt.split("\n\n", 1)[1])
        return {
            "models": [
                {
                    "model": m["model"],
                    "summary": f"Samenvatting voor `{m['model']}`.",
                    "columns_summary": f"Kolomuitleg voor `{m['model']}`.",
                    "rows_summary": f"Rijuitleg voor `{m['model']}`.",
                    "code_summary": f"Codeuitleg voor `{m['model']}`.",
                    "lineage_summary": f"Lineageuitleg voor `{m['model']}`.",
                    "columns": [
                        {"name": c["name"], "explanation": f"Uitleg bij `{c['name']}`."}
                        for c in m["hot_columns"]
                    ],
                }
                for m in body["models_to_explain"]
            ]
        }

    meta = A.enrich_payload_with_ai(payload, runner=fake_runner)
    assert meta["enabled"] is True
    assert meta["models_summarized"] == 4
    assert len(calls) == 1

    by_name = {m["model"]: m for m in payload["datadiff"]["models"]}
    assert by_name["dim_item"]["ai_summary"] == "Samenvatting voor `dim_item`."
    assert by_name["dim_item"]["ai_columns_summary"] == "Kolomuitleg voor `dim_item`."
    assert by_name["dim_item"]["ai_rows_summary"] == "Rijuitleg voor `dim_item`."
    assert by_name["dim_item"]["ai_code_summary"] == "Codeuitleg voor `dim_item`."
    assert by_name["dim_item"]["ai_lineage_summary"] == "Lineageuitleg voor `dim_item`."
    cols = {c["name"]: c for c in by_name["dim_item"]["columns"]}
    assert cols["artikelgroep_name"]["ai_explanation"] == "Uitleg bij `artikelgroep_name`."
    assert "ai_explanation" not in cols["sku"]  # unchanged column stays untouched
    assert "ai_summary" not in by_name["exp_sales_feed"]  # identical model skipped

    # Second run without --force skips already-summarized models (zero new LLM calls)
    meta2 = A.enrich_payload_with_ai(payload, runner=fake_runner)
    assert meta2["enabled"] is True
    assert len(calls) == 1

    # With force=True and only_model, only that model is re-run
    A.enrich_payload_with_ai(payload, only_model="fct_sales_line", force=True, runner=fake_runner)
    assert len(calls) == 2


def test_enrich_payload_fails_soft_on_skip_env_or_runner_error(monkeypatch):
    payload = _fresh_payload()
    monkeypatch.setenv("CI_IMPACT_SKIP_AI", "1")
    meta = A.enrich_payload_with_ai(payload, runner=lambda _: {"models": []})
    assert meta["enabled"] is False and "CI_IMPACT_SKIP_AI" in meta["reason"]

    monkeypatch.delenv("CI_IMPACT_SKIP_AI", raising=False)
    meta_err = A.enrich_payload_with_ai(
        payload,
        runner=lambda _: (_ for _ in ()).throw(RuntimeError("auth expired")),
    )
    assert meta_err["enabled"] is False and "auth expired" in meta_err["reason"]


def _pii_payload() -> dict:
    """One changed customer model with a PII key, a PII column and a harmless column."""
    return {
        "models": [],
        "datadiff": {
            "enabled": True,
            "models": [
                {
                    "model": "stg_customer",
                    "status": "changed",
                    "origin": "own",
                    "key": "customer_no",
                    "rows_prod": 10,
                    "rows_ci": 10,
                    "rows_changed": 2,
                    "columns": [
                        {"name": "customer_no", "status": "key"},
                        {
                            "name": "email", "status": "changed", "changed_rows": 2,
                            "transitions": [{"old": "jan@example.nl", "new": "piet@example.nl", "rows": 2}],
                            "profile": {"prod": {"kind": "text", "n": 10, "distinct": 9, "nulls": 0},
                                        "ci": {"kind": "text", "n": 10, "distinct": 9, "nulls": 0}},
                        },
                        {
                            "name": "amt_total", "status": "changed", "changed_rows": 2,
                            "profile": {"prod": {"kind": "number", "n": 1, "nulls": 0, "sm": 111.5, "av": 111.5, "mn": 111.5, "mx": 111.5},
                                        "ci": {"kind": "number", "n": 1, "nulls": 0, "sm": 222.5, "av": 222.5, "mn": 222.5, "mx": 222.5}},
                        },
                        {
                            "name": "birth_year", "status": "changed", "changed_rows": 2,
                            "profile": {"prod": {"kind": "number", "n": 1, "nulls": 0, "sm": 1987.0, "av": 1987.0, "mn": 1987.0, "mx": 1987.0},
                                        "ci": {"kind": "number", "n": 1, "nulls": 0, "sm": 1988.0, "av": 1988.0, "mn": 1988.0, "mx": 1988.0}},
                        },
                        {
                            "name": "city_group", "status": "changed", "changed_rows": 2,
                            "transitions": [{"old": "Noord", "new": "Zuid", "rows": 2}],
                        },
                    ],
                    "rows": [{
                        "key": "C-00042",
                        "kind": "changed",
                        "cells": {
                            "email": {"old": "jan@example.nl", "new": "piet@example.nl"},
                            "city_group": {"old": "Noord", "new": "Zuid"},
                        },
                    }],
                },
            ],
        },
    }


def _manifest_file(tmp_path: Path, *, model_meta: dict | None = None) -> Path:
    node = {
        "resource_type": "model",
        "name": "stg_customer",
        "meta": model_meta or {},
        "columns": {
            "customer_no": {"name": "customer_no", "meta": {"pii": True}},
            "Email": {"name": "Email", "config": {"meta": {"pii": True}}},
            "city_group": {"name": "city_group", "meta": {}},
            "amt_total": {"name": "amt_total", "meta": {}},
            "birth_year": {"name": "birth_year", "meta": {"pii": True}},
        },
    }
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps({"nodes": {"model.p.stg_customer": node}}))
    return path


def _run_capturing_prompt(
    monkeypatch, cfg: dict, payload: dict | None = None, **kwargs,
) -> tuple[str, dict]:
    monkeypatch.delenv("CI_IMPACT_SKIP_AI", raising=False)
    monkeypatch.setattr(A, "load_config", lambda: cfg)
    prompts: list[str] = []

    def fake_runner(prompt: str) -> dict:
        prompts.append(prompt)
        return {"models": []}

    payload = payload or _pii_payload()
    A.enrich_payload_with_ai(payload, runner=fake_runner, **kwargs)
    assert len(prompts) == 1
    return prompts[0], payload["datadiff"]["ai_summary"]


def test_default_sends_no_row_values(monkeypatch, tmp_path: Path):
    prompt, meta = _run_capturing_prompt(monkeypatch, {}, manifest_path=_manifest_file(tmp_path))
    for value in ("jan@example.nl", "piet@example.nl", "C-00042", "Noord", "Zuid"):
        assert value not in prompt
    assert "sample_rows" not in prompt
    assert '"transition_rows": [2]' in prompt  # counts survive
    for value in ("111.5", "222.5", "1987.0", "1988.0"):
        assert value not in prompt
    for key in ('"mn"', '"mx"', '"sm"', '"av"'):
        assert key not in prompt
    assert '"distinct": 9' in prompt and '"n": 1' in prompt  # profile counts survive
    assert meta["sample_values"] == "off"
    assert "city_group" in prompt and "email" in prompt  # column names survive


def test_sample_values_opt_in_masks_pii_columns_and_key(monkeypatch, tmp_path: Path):
    prompt, meta = _run_capturing_prompt(
        monkeypatch, {"ai_send_sample_values": True}, manifest_path=_manifest_file(tmp_path),
    )
    assert "Noord" in prompt and "Zuid" in prompt  # non-PII values go along
    for value in ("jan@example.nl", "piet@example.nl", "C-00042"):
        assert value not in prompt
    body = json.loads(prompt.split("\n\n", 1)[1])
    sample = body["models_to_explain"][0]["sample_rows"][0]
    assert sample["key"] == A.PII_MASK
    assert sample["cells"]["email"] == A.PII_MASK
    assert meta["sample_values"].startswith("on")
    assert "111.5" in prompt and "222.5" in prompt  # non-PII numeric profile goes along
    assert '"mn"' in prompt
    assert "1987.0" not in prompt and "1988.0" not in prompt  # PII numeric profile stripped


def test_sample_values_opt_in_without_manifest_sends_nothing(monkeypatch, tmp_path: Path):
    prompt, meta = _run_capturing_prompt(
        monkeypatch, {"ai_send_sample_values": True}, manifest_path=tmp_path / "missing.json",
    )
    for value in ("jan@example.nl", "C-00042", "Noord", "Zuid"):
        assert value not in prompt
    assert meta["sample_values"].startswith("off: no readable manifest")


def test_sample_values_opt_in_skips_model_marked_pii(monkeypatch, tmp_path: Path):
    prompt, _ = _run_capturing_prompt(
        monkeypatch, {"ai_send_sample_values": True},
        manifest_path=_manifest_file(tmp_path, model_meta={"pii": True}),
    )
    for value in ("jan@example.nl", "C-00042", "Noord", "Zuid"):
        assert value not in prompt
    assert "sample_rows" not in prompt


def test_manifest_without_nodes_fails_closed(monkeypatch, tmp_path: Path):
    path = tmp_path / "manifest.json"
    path.write_text("{}")
    prompt, meta = _run_capturing_prompt(
        monkeypatch, {"ai_send_sample_values": True}, manifest_path=path,
    )
    assert "Noord" not in prompt and "111.5" not in prompt
    assert meta["sample_values"].startswith("off: no readable manifest")


def test_sample_values_status_off_when_nothing_carries_values(monkeypatch, tmp_path: Path):
    _, meta = _run_capturing_prompt(
        monkeypatch, {"ai_send_sample_values": True},
        manifest_path=_manifest_file(tmp_path, model_meta={"pii": True}),
    )
    assert meta["sample_values"] == "off: nothing to send after PII masking"


def test_sample_values_status_on_when_only_transitions_carry_values(monkeypatch, tmp_path: Path):
    payload = _pii_payload()
    model = payload["datadiff"]["models"][0]
    model["rows"] = []
    model["columns"] = [c for c in model["columns"] if c["name"] == "city_group"]
    prompt, meta = _run_capturing_prompt(
        monkeypatch, {"ai_send_sample_values": True}, payload=payload,
        manifest_path=_manifest_file(tmp_path),
    )
    assert "Noord" in prompt and "sample_rows" not in prompt and '"mn"' not in prompt
    assert meta["sample_values"] == "on (meta.pii masked)"


def test_report_main_passes_manifest_to_enrichment(monkeypatch, tmp_path: Path):
    from ci_impact import report as R

    manifest = tmp_path / "m.json"
    payload = {"datadiff": {"enabled": True}}
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("CI_IMPACT_SKIP_AI", raising=False)
    report_kw: dict = {}
    monkeypatch.setattr(R, "build_report", lambda **kw: report_kw.update(kw) or ("# md", payload))
    calls: list[dict] = []
    monkeypatch.setattr(
        A, "enrich_payload_with_ai", lambda p, **kw: calls.append(kw) or {},
    )
    tests_manifest = tmp_path / "tests_manifest.json"
    monkeypatch.setattr(
        "sys.argv", ["report", "--pr", "1", "--manifest", str(manifest), "--tests-manifest", str(tests_manifest)]
    )
    R.main()
    assert calls == [{"manifest_path": manifest}]
    assert report_kw["tests_manifest"] == tests_manifest
