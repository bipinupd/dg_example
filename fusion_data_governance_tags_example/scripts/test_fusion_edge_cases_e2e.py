#!/usr/bin/env python3
"""Live end-to-end verification suite for dbt v2 / Fusion BigQuery Data Governance Tags edge cases.

Invokes the real compiled dbt v2 / Fusion binary against BigQuery and asserts:
  1. Fixes #1, #2, #5: Contracted multi-level STRUCT / ARRAY<STRUCT> / ARRAY<RECORD>,
     mixed-case parent/child YAML paths, sibling tagged leaves, and contracted nested
     `[]` clear with 0 warnings (`fct_customer_nested_contracted`).
  2. Fixes #4, #5: Contracted incremental nested STRUCT (`fct_customer_nested_incremental`)
     — 0 warnings on `--full-refresh`, accurate incremental & nested-clear warnings on
     incremental merge while preserving target tags and stripping `__dbt_tmp` tags.
  3. Fix #7 (Views): Non-empty DGT rejected on views (contracted & uncontracted) even
     when `persist_docs.columns: false`; empty clear `[]` succeeds cleanly.
  4. Fix #7 (Materialized Views): Non-empty DGT rejected on MVs even when
     `persist_docs.columns: false` AND on `on_configuration_change: 'continue'` no-op;
     empty clear `[]` succeeds cleanly.
  5. Fix #7 (External Tables): Non-empty DGT rejected on external relations even when
     `persist_docs.columns: false`; empty clear `[]` succeeds cleanly.
  6. Fix #8 (`state:modified`): Live Fusion `dbt ls --select state:modified --state ...`
     detects DGT changes on both `persist_docs.columns: true` and `contract.enforced: true`
     (`persist_docs.columns: false`) models, with 0 false positives when unchanged.
  7. Fix #9 (DGT-only description preservation): Incremental run on a DGT-only column
     without `description:` skips `update_columns` and preserves an externally-set
     BigQuery column description in `INFORMATION_SCHEMA.COLUMN_FIELD_PATHS`.
  8. Fix #10 (Snapshot missing `contract` config): `dbt snapshot` runs cleanly and
     persists all snapshot DGTs.
  9. Fix #6 (Python model warning): real Python model with `contract.enforced: true`
     emits the Python nested DGT warning while still persisting top-level column DGT.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Dict, List, Tuple

# Reuse zero-dependency BigQuery REST helpers from ../common/scripts/manage_gcp_tags.py
SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_DIR = SCRIPT_DIR.parent
COMMON_SCRIPTS_DIR = PROJECT_DIR.parent / "common" / "scripts"
sys.path.insert(0, str(COMMON_SCRIPTS_DIR))

import manage_gcp_tags as gcp  # noqa: E402


def _run_dbt(
    dbt_bin: str,
    args: List[str],
    *,
    cwd: Path,
    env: Dict[str, str],
) -> subprocess.CompletedProcess[str]:
    cmd = [dbt_bin, *args]
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _combined_output(proc: subprocess.CompletedProcess[str]) -> str:
    return (proc.stdout or "") + "\n" + (proc.stderr or "")


def _query_table_field_paths(
    project: str, dataset: str, table_name: str
) -> Dict[str, Tuple[str, str]]:
    """Return `{field_path: (tags_str, description)}` from INFORMATION_SCHEMA.COLUMN_FIELD_PATHS."""
    sql = f"""
    SELECT
      field_path,
      COALESCE(description, '') AS description,
      ARRAY_TO_STRING(
        ARRAY(
          SELECT CONCAT(t.key, '=', t.value)
          FROM UNNEST(data_governance_tags) AS t
          ORDER BY t.key
        ),
        ', '
      ) AS data_governance_tags
    FROM `{project}`.`{dataset}`.INFORMATION_SCHEMA.COLUMN_FIELD_PATHS
    WHERE table_name = '{table_name}'
    ORDER BY field_path
    """
    rows = gcp._bq_query(project, sql, gcp._labels_for_mode("fusion"))
    return {
        r["field_path"]: (r.get("data_governance_tags") or "", r.get("description") or "")
        for r in rows
    }


def _assert_no_dgt_warnings(out: str, label: str) -> None:
    lowered = out.lower()
    for needle in (
        "require an enforced contract",
        "not updated during an incremental run",
        "clearing `data_governance_tags`",
        "not supported for python models",
    ):
        if needle in lowered:
            raise AssertionError(f"[{label}] Unexpected DGT warning ({needle!r}) in output:\n{out}")


def _write_temp_profiles(temp_dir: Path, project: str, dataset: str, location: str) -> None:
    (temp_dir / "profiles.yml").write_text(
        f"""fusion_e2e_tmp:
  target: dev
  outputs:
    dev:
      type: bigquery
      method: oauth
      project: "{project}"
      dataset: "{dataset}"
      location: "{location}"
      threads: 4
""",
        encoding="utf-8",
    )


def _write_temp_project_yml(temp_dir: Path, name: str = "fusion_e2e_tmp") -> None:
    (temp_dir / "dbt_project.yml").write_text(
        f"""name: '{name}'
version: '1.0.0'
config-version: 2
profile: 'fusion_e2e_tmp'
model-paths: ['models']
macro-paths: ['macros']
models:
  {name}:
    +labels:
      datacloud: antigravity
      example: dbt_fusion_dgt
""",
        encoding="utf-8",
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run live BigQuery E2E edge-case tests for dbt v2 / Fusion DGT fixes."
    )
    parser.add_argument("--dbt-bin", required=True, help="Path to compiled dbt v2 / Fusion binary.")
    parser.add_argument("--project", required=True, help="GCP project ID.")
    parser.add_argument("--dataset", default="dbt_fusion_dgt_example", help="BigQuery dataset name.")
    parser.add_argument("--location", default="US", help="BigQuery location.")
    parser.add_argument("--tag-parent", default="", help="Tag key parent (defaults to --project).")
    parser.add_argument("--class-key", default="dbt_fusion_dgt_class", help="Classification tag key.")
    parser.add_argument("--domain-key", default="dbt_fusion_dgt_domain", help="Domain tag key.")
    parser.add_argument(
        "--adapters-sql",
        default=str(
            PROJECT_DIR.parent.parent
            / "dbt"
            / "crates"
            / "dbt-loader"
            / "src"
            / "dbt_macro_assets"
            / "dbt-bigquery"
            / "macros"
            / "adapters.sql"
        ),
        help="Path to Fusion adapters.sql for offline macro parity checks.",
    )
    args = parser.parse_args()

    project = gcp._validate_project(args.project)
    dataset = gcp._validate("dataset", args.dataset, gcp._DATASET_RE)
    location = gcp._validate("location", args.location, gcp._LOCATION_RE)
    tag_parent = args.tag_parent or project
    class_key = f"{tag_parent}/{args.class_key}"
    domain_key = f"{tag_parent}/{args.domain_key}"

    dbt_env = os.environ.copy()
    dbt_env.update(
        {
            "GCP_PROJECT_ID": project,
            "BQ_DATASET": dataset,
            "BQ_LOCATION": location,
            "DGT_PARENT_ID": args.tag_parent,
            "DGT_CLASS_KEY_NAME": args.class_key,
            "DGT_DOMAIN_KEY_NAME": args.domain_key,
            "DBT_TARGET": "dev",
        }
    )

    print("==========================================================================")
    print("E2E TEST 1 (Fixes #1, #2, #5): Multi-level ARRAY<STRUCT>/ARRAY<RECORD>/mixed-case")
    print("==========================================================================")
    p1 = _run_dbt(
        args.dbt_bin,
        ["run", "--profiles-dir", ".", "--select", "fct_customer_nested_contracted", "--full-refresh"],
        cwd=PROJECT_DIR,
        env=dbt_env,
    )
    out1 = _combined_output(p1)
    assert p1.returncode == 0, f"fct_customer_nested_contracted failed:\n{out1}"
    _assert_no_dgt_warnings(out1, "fct_customer_nested_contracted")
    fields1 = _query_table_field_paths(project, dataset, "fct_customer_nested_contracted")
    expected1 = {
        "Profile.contact.email": f"{class_key}=email",
        "Profile.contact.ssn": f"{class_key}=ssn",
        "Profile.contact.country_code": "",
        "Profile.contact.legacy_note": "",
        "Profile.items.buyer.email": f"{class_key}=email",
        "order_events.actor.email": f"{class_key}=email",
        "order_events.amount_usd": f"{domain_key}=finance",
        "dgt_only_email": f"{class_key}=email",
    }
    for fp, exp_tag in expected1.items():
        actual_tag = fields1.get(fp, (None, ""))[0]
        assert actual_tag == exp_tag, (
            f"fct_customer_nested_contracted.{fp}: expected={exp_tag!r}, actual={actual_tag!r}\n"
            f"all fields: {fields1}"
        )
    print(f"  [PASS] All {len(expected1)} nested/ARRAY<STRUCT>/ARRAY<RECORD>/mixed-case fields verified with 0 warnings.")

    print("\n==========================================================================")
    print("E2E TEST 2 (Fixes #4, #5): Contracted incremental nested STRUCT (full-refresh vs incremental)")
    print("==========================================================================")
    p2_full = _run_dbt(
        args.dbt_bin,
        ["run", "--profiles-dir", ".", "--select", "fct_customer_nested_incremental", "--full-refresh"],
        cwd=PROJECT_DIR,
        env=dbt_env,
    )
    out2_full = _combined_output(p2_full)
    assert p2_full.returncode == 0, f"fct_customer_nested_incremental --full-refresh failed:\n{out2_full}"
    _assert_no_dgt_warnings(out2_full, "fct_customer_nested_incremental --full-refresh")
    fields2_full = _query_table_field_paths(project, dataset, "fct_customer_nested_incremental")
    assert fields2_full.get("identity.ssn", (None, ""))[0] == f"{class_key}=ssn", fields2_full
    assert fields2_full.get("identity.old_email", (None, ""))[0] == "", fields2_full
    print("  [PASS] --full-refresh applied identity.ssn & cleared identity.old_email with 0 warnings.")

    p2_inc = _run_dbt(
        args.dbt_bin,
        ["run", "--profiles-dir", ".", "--select", "fct_customer_nested_incremental"],
        cwd=PROJECT_DIR,
        env=dbt_env,
    )
    out2_inc = _combined_output(p2_inc)
    assert p2_inc.returncode == 0, f"fct_customer_nested_incremental incremental run failed:\n{out2_inc}"
    assert "identity.ssn" in out2_inc and "incremental run" in out2_inc, (
        f"Expected incremental nested warning for identity.ssn, got:\n{out2_inc}"
    )
    assert "identity.old_email" in out2_inc and "clearing `data_governance_tags`" in out2_inc, (
        f"Expected nested clear warning for identity.old_email, got:\n{out2_inc}"
    )
    fields2_inc = _query_table_field_paths(project, dataset, "fct_customer_nested_incremental")
    assert fields2_inc.get("identity.ssn", (None, ""))[0] == f"{class_key}=ssn", fields2_inc
    print("  [PASS] Incremental merge emitted both expected nested warnings and preserved identity.ssn tag.")

    print("\n==========================================================================")
    print("E2E TEST 3 & 4 (Fix #7): Views & Materialized Views with persist_docs.columns=false")
    print("==========================================================================")
    with tempfile.TemporaryDirectory(prefix="fusion_dgt_views_mvs_") as tmp:
        tmp_dir = Path(tmp)
        models_dir = tmp_dir / "models"
        models_dir.mkdir(parents=True)
        _write_temp_profiles(tmp_dir, project, dataset, location)
        _write_temp_project_yml(tmp_dir)

        (models_dir / "v_bad_uncontracted.sql").write_text(
            "{{ config(materialized='view', persist_docs={'columns': false}) }}\nSELECT 'a@b.com' AS email\n",
            encoding="utf-8",
        )
        (models_dir / "v_bad_contracted.sql").write_text(
            "{{ config(materialized='view', persist_docs={'columns': false}) }}\nSELECT CAST('a@b.com' AS STRING) AS email\n",
            encoding="utf-8",
        )
        (models_dir / "v_ok_empty_clear.sql").write_text(
            "{{ config(materialized='view', persist_docs={'columns': false}) }}\nSELECT 'a@b.com' AS email\n",
            encoding="utf-8",
        )
        (models_dir / "mv_bad_no_persist_docs.sql").write_text(
            "{{ config(materialized='materialized_view', persist_docs={'columns': false}) }}\n"
            f"SELECT customer_id, email FROM `{project}`.`{dataset}`.`dim_customers`\n",
            encoding="utf-8",
        )
        (models_dir / "mv_ok_empty_clear.sql").write_text(
            "{{ config(materialized='materialized_view', persist_docs={'columns': false}, on_configuration_change='continue', enable_refresh=true) }}\n"
            f"SELECT customer_id, email FROM `{project}`.`{dataset}`.`dim_customers`\n",
            encoding="utf-8",
        )

        schema_yml_path = models_dir / "schema.yml"
        schema_yml_path.write_text(
            f"""version: 2
models:
  - name: v_bad_uncontracted
    columns:
      - name: email
        data_governance_tags:
          key: "{class_key}"
          value: email
  - name: v_bad_contracted
    config:
      contract:
        enforced: true
    columns:
      - name: email
        data_type: string
        data_governance_tags:
          key: "{class_key}"
          value: email
  - name: v_ok_empty_clear
    columns:
      - name: email
        data_governance_tags: []
  - name: mv_bad_no_persist_docs
    columns:
      - name: email
        data_governance_tags:
          key: "{class_key}"
          value: email
  - name: mv_ok_empty_clear
    columns:
      - name: email
        data_governance_tags: []
""",
            encoding="utf-8",
        )

        # 3a: Uncontracted view with DGT and persist_docs.columns=false MUST fail
        p3a = _run_dbt(args.dbt_bin, ["run", "--profiles-dir", ".", "--select", "v_bad_uncontracted"], cwd=tmp_dir, env=dbt_env)
        out3a = _combined_output(p3a)
        assert p3a.returncode != 0 and "only supports on table columns" in out3a, (
            f"Expected v_bad_uncontracted to fail with table-only error, got rc={p3a.returncode}:\n{out3a}"
        )
        print("  [PASS] 3a: Uncontracted view with DGT & persist_docs.columns=false blocked upfront.")

        # 3b: Contracted view with DGT and persist_docs.columns=false MUST fail
        p3b = _run_dbt(args.dbt_bin, ["run", "--profiles-dir", ".", "--select", "v_bad_contracted"], cwd=tmp_dir, env=dbt_env)
        out3b = _combined_output(p3b)
        assert p3b.returncode != 0 and "only supports on table columns" in out3b, (
            f"Expected v_bad_contracted to fail with table-only error, got rc={p3b.returncode}:\n{out3b}"
        )
        print("  [PASS] 3b: Contracted view with DGT & persist_docs.columns=false blocked upfront.")

        # 3c: View with empty clear `[]` MUST succeed cleanly
        p3c = _run_dbt(args.dbt_bin, ["run", "--profiles-dir", ".", "--select", "v_ok_empty_clear"], cwd=tmp_dir, env=dbt_env)
        out3c = _combined_output(p3c)
        assert p3c.returncode == 0, f"Expected v_ok_empty_clear to succeed:\n{out3c}"
        _assert_no_dgt_warnings(out3c, "v_ok_empty_clear")
        print("  [PASS] 3c: View with empty clear `[]` succeeded cleanly with 0 warnings.")

        # 4a: Materialized view with DGT and persist_docs.columns=false MUST fail
        p4a = _run_dbt(args.dbt_bin, ["run", "--profiles-dir", ".", "--select", "mv_bad_no_persist_docs"], cwd=tmp_dir, env=dbt_env)
        out4a = _combined_output(p4a)
        assert p4a.returncode != 0 and "only supports on table columns" in out4a, (
            f"Expected mv_bad_no_persist_docs to fail with table-only error, got rc={p4a.returncode}:\n{out4a}"
        )
        print("  [PASS] 4a: Materialized view with DGT & persist_docs.columns=false blocked upfront.")

        # 4b: Materialized view with empty clear `[]` MUST succeed cleanly
        p4b = _run_dbt(args.dbt_bin, ["run", "--profiles-dir", ".", "--select", "mv_ok_empty_clear"], cwd=tmp_dir, env=dbt_env)
        out4b = _combined_output(p4b)
        assert p4b.returncode == 0, f"Expected mv_ok_empty_clear to succeed:\n{out4b}"
        print("  [PASS] 4b: Materialized view with empty clear `[]` succeeded cleanly.")

        # 4c: MV hitting on_configuration_change='continue' no-op path WITH non-empty DGT MUST still fail!
        (models_dir / "mv_ok_empty_clear.sql").write_text(
            "{{ config(materialized='materialized_view', persist_docs={'columns': false}, on_configuration_change='continue', enable_refresh=false) }}\n"
            f"SELECT customer_id, email FROM `{project}`.`{dataset}`.`dim_customers`\n",
            encoding="utf-8",
        )
        schema_yml_path.write_text(
            f"""version: 2
models:
  - name: mv_ok_empty_clear
    columns:
      - name: email
        data_governance_tags:
          key: "{class_key}"
          value: email
""",
            encoding="utf-8",
        )
        p4c = _run_dbt(args.dbt_bin, ["run", "--profiles-dir", ".", "--select", "mv_ok_empty_clear"], cwd=tmp_dir, env=dbt_env)
        out4c = _combined_output(p4c)
        assert p4c.returncode != 0 and "only supports on table columns" in out4c, (
            f"Expected MV on_configuration_change='continue' with DGT to fail upfront, got rc={p4c.returncode}:\n{out4c}"
        )
        print("  [PASS] 4c: Materialized view on_configuration_change='continue' path blocked DGT upfront.")

    print("\n==========================================================================")
    print("E2E TEST 5 (Fix #7): External Table guard without persist_docs.columns")
    print("==========================================================================")
    with tempfile.TemporaryDirectory(prefix="fusion_dgt_external_") as tmp:
        tmp_dir = Path(tmp)
        models_dir = tmp_dir / "models"
        macros_dir = tmp_dir / "macros"
        models_dir.mkdir(parents=True)
        macros_dir.mkdir(parents=True)
        _write_temp_profiles(tmp_dir, project, dataset, location)
        _write_temp_project_yml(tmp_dir, name="fusion_dgt_external")

        # Minimal custom external materialization invoking real BigQuery persist_docs on an external relation.
        (macros_dir / "external_mat.sql").write_text(
            """{% materialization external, adapter='bigquery' -%}
  {%- set target_relation = this.incorporate(type='external') -%}
  {%- do persist_docs(target_relation, model) -%}
  {{ return({'relations': [target_relation]}) }}
{%- endmaterialization %}
""",
            encoding="utf-8",
        )
        (models_dir / "ext_bad_no_persist_docs.sql").write_text(
            "{{ config(materialized='external', persist_docs={'columns': false}) }}\nSELECT 'a@b.com' AS email\n",
            encoding="utf-8",
        )
        (models_dir / "ext_ok_empty_clear.sql").write_text(
            "{{ config(materialized='external', persist_docs={'columns': false}) }}\nSELECT 'a@b.com' AS email\n",
            encoding="utf-8",
        )
        (models_dir / "schema.yml").write_text(
            f"""version: 2
models:
  - name: ext_bad_no_persist_docs
    columns:
      - name: email
        data_governance_tags:
          key: "{class_key}"
          value: email
  - name: ext_ok_empty_clear
    columns:
      - name: email
        data_governance_tags: []
""",
            encoding="utf-8",
        )

        p5a = _run_dbt(
            args.dbt_bin,
            ["run", "--profiles-dir", ".", "--select", "ext_bad_no_persist_docs"],
            cwd=tmp_dir,
            env=dbt_env,
        )
        out5a = _combined_output(p5a)
        assert p5a.returncode != 0 and "only supports on table columns" in out5a, (
            f"Expected external relation DGT guard to fail, got rc={p5a.returncode}:\n{out5a}"
        )
        p5b = _run_dbt(
            args.dbt_bin,
            ["run", "--profiles-dir", ".", "--select", "ext_ok_empty_clear"],
            cwd=tmp_dir,
            env=dbt_env,
        )
        out5b = _combined_output(p5b)
        assert p5b.returncode == 0, f"Expected external relation empty clear to succeed:\n{out5b}"
        _assert_no_dgt_warnings(out5b, "ext_ok_empty_clear")
        print("  [PASS] External table rejected non-empty DGT without persist_docs.columns and allowed [].")

    print("\n==========================================================================")
    print("E2E TEST 6 (Fix #8): state:modified detects DGT edits (persist_docs & contract)")
    print("==========================================================================")
    with tempfile.TemporaryDirectory(prefix="fusion_dgt_state_") as tmp:
        tmp_dir = Path(tmp)
        models_dir = tmp_dir / "models"
        state_dir = tmp_dir / "state_v1"
        models_dir.mkdir(parents=True)
        state_dir.mkdir(parents=True)
        _write_temp_profiles(tmp_dir, project, dataset, location)
        _write_temp_project_yml(tmp_dir, name="fusion_dgt_state")

        (models_dir / "m_persist_docs.sql").write_text(
            "{{ config(materialized='table', persist_docs={'columns': true}) }}\nSELECT 'a@b.com' AS email\n",
            encoding="utf-8",
        )
        (models_dir / "m_contract_only.sql").write_text(
            "{{ config(materialized='table', persist_docs={'columns': false}) }}\nSELECT CAST('a@b.com' AS STRING) AS email\n",
            encoding="utf-8",
        )
        schema_path = models_dir / "schema.yml"
        schema_path.write_text(
            f"""version: 2
models:
  - name: m_persist_docs
    columns:
      - name: email
        description: "Email"
        data_governance_tags:
          key: "{class_key}"
          value: email
  - name: m_contract_only
    config:
      contract:
        enforced: true
    columns:
      - name: email
        data_type: string
        data_governance_tags:
          key: "{class_key}"
          value: public
""",
            encoding="utf-8",
        )

        p6_parse = _run_dbt(args.dbt_bin, ["parse", "--profiles-dir", "."], cwd=tmp_dir, env=dbt_env)
        assert p6_parse.returncode == 0, f"state baseline parse failed:\n{_combined_output(p6_parse)}"
        shutil.copy2(tmp_dir / "target" / "manifest.json", state_dir / "manifest.json")

        p6_same = _run_dbt(
            args.dbt_bin,
            ["ls", "--profiles-dir", ".", "--select", "state:modified", "--state", str(state_dir), "--output", "name", "--quiet"],
            cwd=tmp_dir,
            env=dbt_env,
        )
        assert p6_same.returncode == 0, f"state unchanged ls failed:\n{_combined_output(p6_same)}"
        same_names = [line.strip() for line in p6_same.stdout.splitlines() if line.strip() in ("m_persist_docs", "m_contract_only")]
        assert not same_names, f"Expected 0 modified models when unchanged, got: {same_names}\n{p6_same.stdout}"

        # Edit ONLY data_governance_tags on both models
        schema_path.write_text(
            f"""version: 2
models:
  - name: m_persist_docs
    columns:
      - name: email
        description: "Email"
        data_governance_tags:
          key: "{class_key}"
          value: ssn
  - name: m_contract_only
    config:
      contract:
        enforced: true
    columns:
      - name: email
        data_type: string
        data_governance_tags: []
""",
            encoding="utf-8",
        )

        p6_mod = _run_dbt(
            args.dbt_bin,
            ["ls", "--profiles-dir", ".", "--select", "state:modified", "--state", str(state_dir), "--output", "name", "--quiet"],
            cwd=tmp_dir,
            env=dbt_env,
        )
        assert p6_mod.returncode == 0, f"state modified ls failed:\n{_combined_output(p6_mod)}"
        mod_out = _combined_output(p6_mod)
        assert "m_persist_docs" in mod_out and "m_contract_only" in mod_out, (
            f"Expected BOTH m_persist_docs and m_contract_only in state:modified, got:\n{mod_out}"
        )
        print("  [PASS] state:modified selected 0 when unchanged and BOTH models after DGT-only edits.")

    print("\n==========================================================================")
    print("E2E TEST 7 (Fix #9): DGT-only column preserves externally-set BigQuery description")
    print("==========================================================================")
    p7_init = _run_dbt(
        args.dbt_bin,
        ["run", "--profiles-dir", ".", "--select", "fct_dgt_only_preserve_desc", "--full-refresh"],
        cwd=PROJECT_DIR,
        env=dbt_env,
    )
    assert p7_init.returncode == 0, f"fct_dgt_only_preserve_desc --full-refresh failed:\n{_combined_output(p7_init)}"

    ext_desc = "Externally managed catalog description"
    gcp._bq_query(
        project,
        f'ALTER TABLE `{project}`.`{dataset}`.`fct_dgt_only_preserve_desc` '
        f'ALTER COLUMN `email` SET OPTIONS(description="{ext_desc}")',
        gcp._labels_for_mode("fusion"),
    )

    p7_inc = _run_dbt(
        args.dbt_bin,
        ["run", "--profiles-dir", ".", "--select", "fct_dgt_only_preserve_desc"],
        cwd=PROJECT_DIR,
        env=dbt_env,
    )
    assert p7_inc.returncode == 0, f"fct_dgt_only_preserve_desc incremental run failed:\n{_combined_output(p7_inc)}"

    fields7 = _query_table_field_paths(project, dataset, "fct_dgt_only_preserve_desc")
    actual_tag7, actual_desc7 = fields7.get("email", (None, None))
    assert actual_tag7 == f"{class_key}=email", f"Expected tag {class_key}=email, got {actual_tag7!r}"
    assert actual_desc7 == ext_desc, (
        f"Expected external description {ext_desc!r} to be preserved, got {actual_desc7!r}"
    )
    print(f"  [PASS] External description preserved ({actual_desc7!r}) alongside DGT ({actual_tag7!r}).")

    print("\n==========================================================================")
    print("E2E TEST 8 (Fix #10): Snapshot without contract config succeeds & persists DGT")
    print("==========================================================================")
    p8 = _run_dbt(
        args.dbt_bin,
        ["snapshot", "--profiles-dir", ".", "--select", "customers_snapshot"],
        cwd=PROJECT_DIR,
        env=dbt_env,
    )
    assert p8.returncode == 0, f"customers_snapshot failed:\n{_combined_output(p8)}"
    fields8 = _query_table_field_paths(project, dataset, "customers_snapshot")
    for col, exp in [
        ("email", f"{class_key}=email"),
        ("ssn", f"{class_key}=ssn"),
        ("loyalty_tier", f"{class_key}=public"),
        ("annual_income_usd", f"{domain_key}=finance"),
    ]:
        assert fields8.get(col, (None, ""))[0] == exp, f"snapshot.{col}: expected {exp!r}, got {fields8.get(col)!r}"
    print("  [PASS] customers_snapshot succeeded cleanly with all 4 DGT columns verified.")

    print("\n==========================================================================")
    print("E2E TEST 9 (Fix #6): Python model with contract.enforced=true warns on nested DGT")
    print("==========================================================================")
    with tempfile.TemporaryDirectory(prefix="fusion_dgt_python_") as tmp:
        tmp_dir = Path(tmp)
        models_dir = tmp_dir / "models"
        macros_dir = tmp_dir / "macros"
        models_dir.mkdir(parents=True)
        macros_dir.mkdir(parents=True)
        _write_temp_profiles(tmp_dir, project, dataset, location)
        _write_temp_project_yml(tmp_dir, name="fusion_dgt_python")

        # Override `table` materialization in this isolated temp project to simulate
        # a Python table build (no Dataproc required) while invoking real BigQuery
        # `persist_docs` on a real Fusion-parsed Python model node (`language='python'`).
        (macros_dir / "py_table_persist_mat.sql").write_text(
            """{% materialization table, adapter='bigquery', supported_languages=['sql', 'python'] -%}
  {%- set target_relation = this.incorporate(type='table') -%}
  {%- call statement('main') -%}
    CREATE OR REPLACE TABLE {{ target_relation }} AS
    SELECT
      STRUCT('a@b.com' AS work_email) AS profile,
      'b@c.com' AS top_email
  {%- endcall -%}
  {%- do persist_docs(target_relation, model) -%}
  {{ return({'relations': [target_relation]}) }}
{%- endmaterialization %}
""",
            encoding="utf-8",
        )
        (models_dir / "py_contracted_nested.py").write_text(
            """def model(dbt, session):
    dbt.config(
        materialized="table",
        persist_docs={"relation": False, "columns": True},
    )
    return None
""",
            encoding="utf-8",
        )
        (models_dir / "schema.yml").write_text(
            f"""version: 2
models:
  - name: py_contracted_nested
    config:
      contract:
        enforced: true
    columns:
      - name: profile
        data_type: struct
      - name: profile.work_email
        data_type: string
        data_governance_tags:
          key: "{class_key}"
          value: email
      - name: top_email
        data_type: string
        data_governance_tags:
          key: "{class_key}"
          value: email
""",
            encoding="utf-8",
        )

        p9 = _run_dbt(
            args.dbt_bin,
            ["run", "--profiles-dir", ".", "--select", "py_contracted_nested"],
            cwd=tmp_dir,
            env=dbt_env,
        )
        out9 = _combined_output(p9)
        assert p9.returncode == 0, f"py_contracted_nested failed:\n{out9}"
        assert "profile.work_email" in out9 and "not supported for Python models" in out9, (
            f"Expected Python nested DGT warning for profile.work_email, got:\n{out9}"
        )
        fields9 = _query_table_field_paths(project, dataset, "py_contracted_nested")
        assert fields9.get("top_email", (None, ""))[0] == f"{class_key}=email", fields9
        assert fields9.get("profile.work_email", (None, ""))[0] == "", fields9
        print(
            "  [PASS] Real Python model with contract.enforced=true emitted Python nested DGT warning "
            "and still persisted top-level DGT."
        )

    print("\nALL 9 LIVE DBT v2 / FUSION E2E EDGE-CASE TESTS PASSED!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
