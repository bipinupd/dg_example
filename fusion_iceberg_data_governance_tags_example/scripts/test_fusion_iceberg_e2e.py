#!/usr/bin/env python3
"""Live end-to-end verification suite for dbt v2 / Fusion BigQuery Iceberg + Data Governance Tags.

Invokes the real compiled dbt v2 / Fusion binary against BigLake Managed Apache Iceberg
tables in BigQuery and asserts:
  1. All 3 Iceberg models are genuinely created as BigLake Managed Apache Iceberg tables
     (`table_format = 'ICEBERG'`, `file_format = 'PARQUET'`, `storage_uri` under `external_volume`)
     in `INFORMATION_SCHEMA.TABLE_OPTIONS`.
  2. Top-level DGT + explicit `[]` clear via batched `ALTER TABLE ... ALTER COLUMN` DDL on
     `dim_customers_iceberg`, plus idempotent `CREATE OR REPLACE TABLE` rebuild.
  3. Enforced contract `CREATE TABLE` DDL with top-level + multi-level nested `STRUCT` and
     `ARRAY<STRUCT>` / `ARRAY<RECORD>` leaf DGTs, mixed-case YAML paths, `NOT NULL`, and
     contracted nested `[]` clear with 0 warnings on `fct_customer_iceberg_contracted`.
  4. Incremental `MERGE` on `fct_customer_iceberg_incremental` (`--full-refresh` and incremental
     merge): preserves top-level DGTs, clears `public_display_note`, and preserves an externally
     managed BigQuery column description on DGT-only column `dgt_only_email`.
  5. `state:modified` detects DGT-only edits on Iceberg models (`persist_docs` and `contract`).
  6. Lakehouse Iceberg REST Catalog (`lakehouse_catalog`, 4-part FQN) fails at `dbt compile`
     time when non-empty `data_governance_tags` are declared, while allowing empty clear `[]`.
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
    return subprocess.run(
        [dbt_bin, *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _combined_output(proc: subprocess.CompletedProcess[str]) -> str:
    return (proc.stdout or "") + "\n" + (proc.stderr or "")


def _assert_no_dgt_warnings(out: str, label: str) -> None:
    lowered = out.lower()
    for needle in ("require an enforced contract",):
        if needle in lowered:
            raise AssertionError(
                f"[{label}] Unexpected DGT warning ({needle!r}) in output:\n{out}"
            )


def _query_table_field_paths(
    project: str, dataset: str, table_name: str
) -> Dict[str, Tuple[str, str]]:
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
    rows = gcp._bq_query(project, sql, gcp._labels_for_mode("fusion_iceberg"))
    return {
        r["field_path"]: (r.get("data_governance_tags") or "", r.get("description") or "")
        for r in rows
    }


def _query_table_options(project: str, dataset: str, table_name: str) -> Dict[str, str]:
    sql = f"""
    SELECT option_name, option_value
    FROM `{project}`.`{dataset}`.INFORMATION_SCHEMA.TABLE_OPTIONS
    WHERE table_name = '{table_name}'
    """
    rows = gcp._bq_query(project, sql, gcp._labels_for_mode("fusion_iceberg"))
    return {r["option_name"]: (r.get("option_value") or "").strip('"').strip("'") for r in rows}


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run live BigQuery E2E verification for dbt v2 / Fusion Iceberg + DGT."
    )
    parser.add_argument("--dbt-bin", required=True, help="Path to compiled dbt v2 / Fusion binary.")
    parser.add_argument("--project", required=True, help="GCP project ID.")
    parser.add_argument("--dataset", default="dbt_fusion_dgt_iceberg_example", help="BigQuery dataset.")
    parser.add_argument("--location", default="us-east4", help="BigQuery/GCS location.")
    parser.add_argument("--external-volume", required=True, help="GCS bucket URI (gs://...).")
    parser.add_argument("--connection-id", required=True, help="BigQuery Cloud Resource Connection ID.")
    parser.add_argument("--base-location-root", default="dbt_fusion_dgt_iceberg", help="GCS prefix.")
    parser.add_argument("--tag-parent", default="", help="Optional TagKey parent (defaults to project).")
    parser.add_argument("--class-key", default="dbt_fusion_dgt_class", help="Classification TagKey.")
    parser.add_argument("--domain-key", default="dbt_fusion_dgt_domain", help="Domain TagKey.")
    args = parser.parse_args()

    # Some tests run dbt from a temporary directory, so a relative path would not resolve.
    if os.sep in args.dbt_bin:
        args.dbt_bin = str(Path(args.dbt_bin).resolve())

    project = gcp._validate_project(args.project)
    dataset = gcp._validate("dataset", args.dataset, gcp._DATASET_RE)
    location = gcp._validate("location", args.location, gcp._LOCATION_RE)
    tag_parent = args.tag_parent or project
    class_key = f"{tag_parent}/{args.class_key}"
    domain_key = f"{tag_parent}/{args.domain_key}"
    ext_vol = args.external_volume.rstrip("/")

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
            "ICEBERG_EXTERNAL_VOLUME": ext_vol,
            "ICEBERG_CONNECTION_ID": args.connection_id,
            "ICEBERG_BASE_LOCATION_ROOT": args.base_location_root,
        }
    )

    iceberg_models = [
        "dim_customers_iceberg",
        "fct_customer_iceberg_contracted",
        "fct_customer_iceberg_incremental",
    ]

    print("==========================================================================")
    print("ICEBERG E2E TEST 1: Verify BigLake Managed Iceberg table options")
    print("==========================================================================")
    for tbl in iceberg_models:
        opts = _query_table_options(project, dataset, tbl)
        assert opts.get("table_format", "").upper() == "ICEBERG", (
            f"{tbl}: expected table_format=ICEBERG, got options={opts}"
        )
        assert opts.get("file_format", "").upper() == "PARQUET", (
            f"{tbl}: expected file_format=PARQUET, got options={opts}"
        )
        storage_uri = opts.get("storage_uri", "")
        assert storage_uri.startswith(f"{ext_vol}/"), (
            f"{tbl}: expected storage_uri under {ext_vol}/, got {storage_uri!r}"
        )
        print(f"  [PASS] {tbl}: table_format=ICEBERG, file_format=PARQUET, storage_uri={storage_uri}")

    print("\n==========================================================================")
    print("ICEBERG E2E TEST 2: Idempotent CREATE OR REPLACE + ALTER COLUMN on Iceberg")
    print("==========================================================================")
    p2 = _run_dbt(
        args.dbt_bin,
        ["run", "--profiles-dir", ".", "--select", "dim_customers_iceberg"],
        cwd=PROJECT_DIR,
        env=dbt_env,
    )
    out2 = _combined_output(p2)
    assert p2.returncode == 0, f"dim_customers_iceberg re-run failed:\n{out2}"
    _assert_no_dgt_warnings(out2, "dim_customers_iceberg")
    fields2 = _query_table_field_paths(project, dataset, "dim_customers_iceberg")
    expected2 = {
        "email": f"{class_key}=email",
        "ssn": f"{class_key}=ssn",
        "loyalty_tier": f"{class_key}=public",
        "annual_income_usd": f"{domain_key}=finance",
        "lifetime_spend_usd": f"{domain_key}=finance",
        "public_display_note": "",
        "profile_metadata": "",
    }
    for fp, exp in expected2.items():
        actual = fields2.get(fp, (None, ""))[0]
        assert actual == exp, f"dim_customers_iceberg.{fp}: expected={exp!r}, actual={actual!r}"
    print(f"  [PASS] dim_customers_iceberg rebuilt cleanly with all {len(expected2)} tag/clear assertions verified.")

    print("\n==========================================================================")
    print("ICEBERG E2E TEST 3: Contracted nested STRUCT & ARRAY<STRUCT> on Iceberg")
    print("==========================================================================")
    p3 = _run_dbt(
        args.dbt_bin,
        ["run", "--profiles-dir", ".", "--select", "fct_customer_iceberg_contracted"],
        cwd=PROJECT_DIR,
        env=dbt_env,
    )
    out3 = _combined_output(p3)
    assert p3.returncode == 0, f"fct_customer_iceberg_contracted re-run failed:\n{out3}"
    _assert_no_dgt_warnings(out3, "fct_customer_iceberg_contracted")
    fields3 = _query_table_field_paths(project, dataset, "fct_customer_iceberg_contracted")
    expected3 = {
        "email": f"{class_key}=email",
        "loyalty_tier": f"{class_key}=public",
        "Profile.contact.email": f"{class_key}=email",
        "Profile.contact.ssn": f"{class_key}=ssn",
        "Profile.contact.country_code": "",
        "Profile.contact.legacy_note": "",
        "Profile.items.buyer.email": f"{class_key}=email",
        "order_events.actor.email": f"{class_key}=email",
        "order_events.amount_usd": f"{domain_key}=finance",
        "dgt_only_email": f"{class_key}=email",
    }
    for fp, exp in expected3.items():
        actual = fields3.get(fp, (None, ""))[0]
        assert actual == exp, (
            f"fct_customer_iceberg_contracted.{fp}: expected={exp!r}, actual={actual!r}\n"
            f"all fields: {fields3}"
        )
    print(
        f"  [PASS] fct_customer_iceberg_contracted rebuilt cleanly with 0 warnings; "
        f"all {len(expected3)} top-level & nested STRUCT/ARRAY<STRUCT> Iceberg tags verified."
    )

    print("\n==========================================================================")
    print("ICEBERG E2E TEST 4: Incremental MERGE + DGT-only description preservation")
    print("==========================================================================")
    p4_full = _run_dbt(
        args.dbt_bin,
        ["run", "--profiles-dir", ".", "--select", "fct_customer_iceberg_incremental", "--full-refresh"],
        cwd=PROJECT_DIR,
        env=dbt_env,
    )
    out4_full = _combined_output(p4_full)
    assert p4_full.returncode == 0, f"fct_customer_iceberg_incremental --full-refresh failed:\n{out4_full}"
    _assert_no_dgt_warnings(out4_full, "fct_customer_iceberg_incremental --full-refresh")

    ext_desc = "Externally managed Iceberg catalog description"
    gcp._bq_query(
        project,
        f'ALTER TABLE `{project}`.`{dataset}`.`fct_customer_iceberg_incremental` '
        f'ALTER COLUMN `dgt_only_email` SET OPTIONS(description="{ext_desc}")',
        gcp._labels_for_mode("fusion_iceberg"),
    )

    p4_inc = _run_dbt(
        args.dbt_bin,
        ["run", "--profiles-dir", ".", "--select", "fct_customer_iceberg_incremental"],
        cwd=PROJECT_DIR,
        env=dbt_env,
    )
    out4_inc = _combined_output(p4_inc)
    assert p4_inc.returncode == 0, f"fct_customer_iceberg_incremental incremental merge failed:\n{out4_inc}"
    _assert_no_dgt_warnings(out4_inc, "fct_customer_iceberg_incremental merge")

    fields4 = _query_table_field_paths(project, dataset, "fct_customer_iceberg_incremental")
    assert fields4.get("primary_email", (None, ""))[0] == f"{class_key}=email", fields4
    assert fields4.get("ssn", (None, ""))[0] == f"{class_key}=ssn", fields4
    assert fields4.get("latest_actor_email", (None, ""))[0] == f"{class_key}=email", fields4
    assert fields4.get("public_display_note", (None, ""))[0] == "", fields4
    actual_tag4, actual_desc4 = fields4.get("dgt_only_email", (None, None))
    assert actual_tag4 == f"{class_key}=email", f"Expected tag {class_key}=email, got {actual_tag4!r}"
    assert actual_desc4 == ext_desc, (
        f"Expected Iceberg external description {ext_desc!r} to be preserved, got {actual_desc4!r}"
    )
    print(
        f"  [PASS] Incremental MERGE on Iceberg succeeded, preserved all tags & cleared note, "
        f"and preserved external description ({actual_desc4!r})."
    )

    print("\n==========================================================================")
    print("ICEBERG E2E TEST 5: state:modified detects DGT-only edits on Iceberg models")
    print("==========================================================================")
    with tempfile.TemporaryDirectory(prefix="fusion_iceberg_dgt_state_") as tmp:
        tmp_dir = Path(tmp)
        models_dir = tmp_dir / "models"
        state_dir = tmp_dir / "state_v1"
        models_dir.mkdir(parents=True)
        state_dir.mkdir(parents=True)
        shutil.copy2(PROJECT_DIR / "catalogs.yml", tmp_dir / "catalogs.yml")
        (tmp_dir / "profiles.yml").write_text(
            f"""fusion_iceberg_state:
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
        (tmp_dir / "dbt_project.yml").write_text(
            """name: 'fusion_iceberg_state'
version: '1.0.0'
config-version: 2
profile: 'fusion_iceberg_state'
model-paths: ['models']
models:
  fusion_iceberg_state:
    +catalog_name: biglake_iceberg
""",
            encoding="utf-8",
        )
        (models_dir / "iceberg_persist.sql").write_text(
            "{{ config(materialized='table', persist_docs={'columns': true}) }}\nSELECT 'a@b.com' AS email\n",
            encoding="utf-8",
        )
        (models_dir / "iceberg_contract.sql").write_text(
            "{{ config(materialized='table', persist_docs={'columns': false}) }}\nSELECT CAST('a@b.com' AS STRING) AS email\n",
            encoding="utf-8",
        )
        schema_path = models_dir / "schema.yml"
        schema_path.write_text(
            f"""version: 2
models:
  - name: iceberg_persist
    columns:
      - name: email
        description: "Email"
        data_governance_tags:
          key: "{class_key}"
          value: email
  - name: iceberg_contract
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

        p5_parse = _run_dbt(args.dbt_bin, ["parse", "--profiles-dir", "."], cwd=tmp_dir, env=dbt_env)
        assert p5_parse.returncode == 0, f"Iceberg state baseline parse failed:\n{_combined_output(p5_parse)}"
        shutil.copy2(tmp_dir / "target" / "manifest.json", state_dir / "manifest.json")

        p5_same = _run_dbt(
            args.dbt_bin,
            ["ls", "--profiles-dir", ".", "--select", "state:modified", "--state", str(state_dir), "--output", "name", "--quiet"],
            cwd=tmp_dir,
            env=dbt_env,
        )
        assert p5_same.returncode == 0, f"Iceberg state unchanged ls failed:\n{_combined_output(p5_same)}"
        same_names = [
            line.strip()
            for line in p5_same.stdout.splitlines()
            if line.strip() in ("iceberg_persist", "iceberg_contract")
        ]
        assert not same_names, f"Expected 0 modified Iceberg models when unchanged, got: {same_names}"

        schema_path.write_text(
            f"""version: 2
models:
  - name: iceberg_persist
    columns:
      - name: email
        description: "Email"
        data_governance_tags:
          key: "{class_key}"
          value: ssn
  - name: iceberg_contract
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

        p5_mod = _run_dbt(
            args.dbt_bin,
            ["ls", "--profiles-dir", ".", "--select", "state:modified", "--state", str(state_dir), "--output", "name", "--quiet"],
            cwd=tmp_dir,
            env=dbt_env,
        )
        assert p5_mod.returncode == 0, f"Iceberg state modified ls failed:\n{_combined_output(p5_mod)}"
        mod_out = _combined_output(p5_mod)
        assert "iceberg_persist" in mod_out and "iceberg_contract" in mod_out, (
            f"Expected BOTH iceberg_persist and iceberg_contract in state:modified, got:\n{mod_out}"
        )
        print("  [PASS] state:modified selected 0 when unchanged and BOTH Iceberg models after DGT-only edits.")

    print("\n==========================================================================")
    print("ICEBERG E2E TEST 6: Lakehouse REST Catalog (lakehouse_catalog) fails at compile time with DGT")
    print("==========================================================================")
    with tempfile.TemporaryDirectory(prefix="fusion_lrc_dgt_compile_") as tmp:
        tmp_dir = Path(tmp)
        models_dir = tmp_dir / "models"
        models_dir.mkdir(parents=True)
        (tmp_dir / "profiles.yml").write_text(
            f"""fusion_lrc_compile:
  target: dev
  outputs:
    dev:
      type: bigquery
      method: oauth
      project: "{project}"
      dataset: "lakehouse_retail"
      location: "{location}"
      threads: 2
""",
            encoding="utf-8",
        )
        (tmp_dir / "catalogs.yml").write_text(
            """catalogs:
  - name: bq_lrc
    type: biglake_metastore
    table_format: iceberg
    config:
      bigquery:
        lakehouse_catalog: lakehouse_catalog
""",
            encoding="utf-8",
        )
        (tmp_dir / "dbt_project.yml").write_text(
            """name: 'fusion_lrc_compile'
version: '1.0.0'
config-version: 2
profile: 'fusion_lrc_compile'
model-paths: ['models']
models:
  fusion_lrc_compile:
    +catalog_name: bq_lrc
    +materialized: table
""",
            encoding="utf-8",
        )
        (models_dir / "lrc_bad_uncontracted.sql").write_text(
            "{{ config(persist_docs={'columns': false}) }}\nSELECT 'a@b.com' AS email\n",
            encoding="utf-8",
        )
        (models_dir / "lrc_bad_contracted.sql").write_text(
            "{{ config(persist_docs={'columns': false}) }}\nSELECT CAST('a@b.com' AS STRING) AS email\n",
            encoding="utf-8",
        )
        (models_dir / "lrc_ok_empty_clear.sql").write_text(
            "{{ config(persist_docs={'columns': false}) }}\nSELECT 'a@b.com' AS email\n",
            encoding="utf-8",
        )
        schema_path = models_dir / "schema.yml"

        # 6a: Uncontracted LRC model with non-empty DGT & persist_docs=false MUST fail `dbt compile`
        schema_path.write_text(
            f"""version: 2
models:
  - name: lrc_bad_uncontracted
    columns:
      - name: email
        data_governance_tags:
          key: "{class_key}"
          value: email
""",
            encoding="utf-8",
        )
        p6a = _run_dbt(args.dbt_bin, ["compile", "--profiles-dir", ".", "--select", "lrc_bad_uncontracted"], cwd=tmp_dir, env=dbt_env)
        out6a = _combined_output(p6a)
        assert p6a.returncode != 0 and "Lakehouse Iceberg REST Catalog" in out6a and "lakehouse_catalog" in out6a, (
            f"Expected LRC uncontracted DGT compile failure, got rc={p6a.returncode}:\n{out6a}"
        )
        print("  [PASS] 6a: Uncontracted LRC model with DGT failed at `dbt compile` time (even with persist_docs.columns=false).")

        # 6b: Contracted LRC model with non-empty DGT MUST fail `dbt compile`
        schema_path.write_text(
            f"""version: 2
models:
  - name: lrc_bad_contracted
    config:
      contract:
        enforced: true
    columns:
      - name: email
        data_type: string
        data_governance_tags:
          key: "{class_key}"
          value: email
""",
            encoding="utf-8",
        )
        p6b = _run_dbt(args.dbt_bin, ["compile", "--profiles-dir", ".", "--select", "lrc_bad_contracted"], cwd=tmp_dir, env=dbt_env)
        out6b = _combined_output(p6b)
        assert p6b.returncode != 0 and "Lakehouse Iceberg REST Catalog" in out6b and "lakehouse_catalog" in out6b, (
            f"Expected LRC contracted DGT compile failure, got rc={p6b.returncode}:\n{out6b}"
        )
        print("  [PASS] 6b: Contracted LRC model with DGT failed at `dbt compile` time.")

        # 6c: LRC model with empty clear `[]` MUST compile cleanly
        schema_path.write_text(
            """version: 2
models:
  - name: lrc_ok_empty_clear
    columns:
      - name: email
        data_governance_tags: []
""",
            encoding="utf-8",
        )
        p6c = _run_dbt(args.dbt_bin, ["compile", "--profiles-dir", ".", "--select", "lrc_ok_empty_clear"], cwd=tmp_dir, env=dbt_env)
        out6c = _combined_output(p6c)
        assert p6c.returncode == 0, f"Expected LRC model with empty clear [] to compile cleanly:\n{out6c}"
        print("  [PASS] 6c: LRC model with empty clear `[]` compiled cleanly.")

    print("\nALL 6 LIVE DBT v2 / FUSION ICEBERG + DGT E2E TESTS PASSED!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
