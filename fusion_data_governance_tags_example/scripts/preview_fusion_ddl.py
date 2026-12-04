#!/usr/bin/env python3
"""Render & verify exact dbt v2 / Fusion BigQuery ALTER TABLE DDL offline.

Loads the real `bigquery__persist_docs` and
`bigquery__get_alter_column_data_governance_tags_sql` macros directly from
`dbt/dbt/crates/dbt-loader/src/dbt_macro_assets/dbt-bigquery/macros/adapters.sql`
and evaluates them against this project's compiled `target/manifest.json` so you
can inspect and validate every Fusion DDL statement, ordered rollback sequence,
and fast-fail compiler guard without executing any BigQuery writes.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List

import jinja2


class _CompilerError(RuntimeError):
    pass


class _ExceptionsStub:
    def __init__(self) -> None:
        self.warnings: List[str] = []

    def raise_compiler_error(self, msg: str) -> None:
        raise _CompilerError(msg)

    def warn(self, msg: str) -> None:
        self.warnings.append(msg)


class _ColumnStub:
    def __init__(self, flat_names: List[str]):
        self._flat_names = flat_names

    def flatten(self) -> List["_FlatCol"]:
        return [_FlatCol(n) for n in self._flat_names]


class _FlatCol:
    def __init__(self, name: str):
        self.name = name


class _RelationStub:
    def __init__(self, rtype: str, database: str, schema: str, identifier: str):
        self.type = rtype
        self.database = database
        self.schema = schema
        self.identifier = identifier

    def __str__(self) -> str:
        return f"`{self.database}`.`{self.schema}`.`{self.identifier}`"


class _ContractStub:
    def __init__(self, enforced: bool):
        self.enforced = enforced


class _ConfigStub:
    def __init__(
        self,
        contract_enforced: bool | None = None,
        persist_columns: bool = True,
    ):
        self._contract_enforced = contract_enforced
        self._persist_columns = persist_columns

    def persist_relation_docs(self) -> bool:
        return False

    def persist_column_docs(self) -> bool:
        return self._persist_columns

    def get(self, key: str, default: Any = None) -> Any:
        if key == "contract":
            if self._contract_enforced is None:
                return default
            return _ContractStub(self._contract_enforced)
        return default


def _extract_first_tag_key(raw_tags: Any) -> str:
    if isinstance(raw_tags, list) and raw_tags and isinstance(raw_tags[0], dict) and "key" in raw_tags[0]:
        return str(raw_tags[0]["key"])
    if isinstance(raw_tags, dict) and "key" in raw_tags:
        return str(raw_tags["key"])
    raise AssertionError(
        f"Expected {{'key': ..., 'value': ...}} or [{{'key': ..., 'value': ...}}] in manifest, got: {raw_tags!r}"
    )


def _extract_macro(src: str, macro_name: str) -> str:
    marker = f"{{% macro {macro_name}("
    start = src.index(marker)
    end_idx = src.index("endmacro %}", start) + len("endmacro %}")
    return src[start:end_idx]


def _build_env(adapters_sql_path: Path) -> jinja2.Environment:
    raw_sql = adapters_sql_path.read_text(encoding="utf-8")
    m_validate_non_table = _extract_macro(
        raw_sql, "bigquery__validate_no_data_governance_tags_on_non_table"
    )
    m_persist = _extract_macro(raw_sql, "bigquery__persist_docs")
    m_persist_impl = _extract_macro(raw_sql, "bigquery__persist_docs_impl")
    m_get_sql = _extract_macro(raw_sql, "bigquery__get_alter_column_data_governance_tags_sql")
    m_alter_comment = _extract_macro(raw_sql, "bigquery__alter_column_comment")

    env = jinja2.Environment(extensions=["jinja2.ext.do"])
    env.globals["return"] = lambda val="": val
    env.globals["exceptions"] = _ExceptionsStub()
    env.globals["_macros_src"] = "\n".join(
        [m_validate_non_table, m_alter_comment, m_get_sql, m_persist_impl, m_persist]
    )
    return env


def _render_ddl_for_node(
    env: jinja2.Environment,
    relation: _RelationStub,
    columns: Dict[str, Any],
    record_columns: List[str] | None = None,
) -> str:
    class _Adapter:
        def quote(self, name: str) -> str:
            return f"`{name}`"

    tmpl = env.from_string(
        env.globals["_macros_src"]
        + "\n{{ bigquery__get_alter_column_data_governance_tags_sql(relation, column_dict, record_columns) }}"
    )
    return tmpl.render(
        adapter=_Adapter(),
        relation=relation,
        column_dict=columns,
        record_columns=record_columns,
    ).strip()


def _simulate_persist_docs_order(
    env: jinja2.Environment,
    relation: _RelationStub,
    columns: Dict[str, Any],
    flat_schema_paths: List[str],
    contract_enforced: bool | None = None,
    *,
    table_rebuilt: bool = True,
    persist_columns: bool = True,
    language: str = "sql",
) -> tuple[List[str], List[str]]:
    events: List[str] = []
    exceptions = _ExceptionsStub()

    class _Adapter:
        def quote(self, name: str) -> str:
            return f"`{name}`"

        def get_columns_in_relation(self, _rel: Any) -> List[_ColumnStub]:
            return [_ColumnStub(flat_schema_paths)]

        def update_columns(self, _rel: Any, _cols: Dict[str, Any]) -> None:
            events.append("ADBC adapter.update_columns(descriptions + legacy policy_tags)")

    def _run_query(sql: str) -> None:
        events.append("SQL run_query:\n" + sql.strip())

    def _validate_doc_columns(_rel: Any, model_cols: Dict[str, Any], valid_names: List[str]) -> Dict[str, Any]:
        valid_lower = {v.lower() for v in valid_names}
        return {k: v for k, v in model_cols.items() if k.lower() in valid_lower}

    def _alter_column_comment(rel: Any, cols: Dict[str, Any]) -> None:
        events.append("ADBC adapter.update_columns(descriptions + legacy policy_tags)")

    call_expr = (
        "{% do bigquery__persist_docs(relation, model, false, true) %}"
        if table_rebuilt
        else "{% do bigquery__persist_docs_impl(relation, model, false, true, false) %}"
    )
    tmpl = env.from_string(env.globals["_macros_src"] + "\n" + call_expr)
    tmpl.render(
        adapter=_Adapter(),
        config=_ConfigStub(
            contract_enforced=contract_enforced, persist_columns=persist_columns
        ),
        exceptions=exceptions,
        relation=relation,
        model={"columns": columns, "description": "", "language": language},
        dbt_version="2.0.0",
        run_query=_run_query,
        validate_doc_columns=_validate_doc_columns,
        alter_column_comment=_alter_column_comment,
    )
    return events, exceptions.warnings


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Preview & validate exact dbt v2 / Fusion BigQuery DDL from adapters.sql."
    )
    parser.add_argument(
        "--manifest",
        default="target/manifest.json",
        help="Path to compiled manifest.json (default: target/manifest.json).",
    )
    parser.add_argument(
        "--adapters-sql",
        default="../../dbt/crates/dbt-loader/src/dbt_macro_assets/dbt-bigquery/macros/adapters.sql",
        help="Path to Fusion's dbt-bigquery adapters.sql macro file.",
    )
    args = parser.parse_args()

    manifest_path = Path(args.manifest)
    adapters_sql_path = Path(args.adapters_sql)
    if not manifest_path.exists():
        print(f"ERROR: {manifest_path} not found. Run `make compile` first.", file=sys.stderr)
        return 1
    if not adapters_sql_path.exists():
        print(f"ERROR: Fusion adapters.sql not found at {adapters_sql_path}.", file=sys.stderr)
        return 1

    env = _build_env(adapters_sql_path)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    print("==========================================================================")
    print("1. GENERATED dbt v2 / FUSION ALTER TABLE DDL FOR PROJECT RESOURCES")
    print("==========================================================================")

    rec_map = {
        "fct_customer_profiles": ["profile_metadata"],
        "dim_customers_contracted": ["identity"],
        "fct_customer_nested_contracted": [
            "profile",
            "profile.contact",
            "profile.items",
            "profile.items.buyer",
            "order_events",
            "order_events.actor",
        ],
        "fct_customer_nested_incremental": ["identity"],
    }

    ddl_count = 0
    for _uid, node in sorted(manifest["nodes"].items()):
        rtype = node["resource_type"]
        if rtype not in ("model", "seed", "snapshot"):
            continue
        mat = node["config"].get("materialized", "")
        rel_type = "view" if mat == "view" else "table"
        rel = _RelationStub(rel_type, node["database"], node["schema"], node["alias"])
        cols = node.get("columns", {})
        rec_cols = rec_map.get(node["name"], [])

        ddl = _render_ddl_for_node(env, rel, cols, record_columns=rec_cols)
        if ddl:
            ddl_count += 1
            print(f"\n-- [{rtype}:{mat}] {node['name']} --")
            print(ddl + ";")
        else:
            print(f"\n-- [{rtype}:{mat}] {node['name']} -- (no top-level ALTER DGT DDL emitted)")

    assert ddl_count == 8, f"Expected ALTER DDL for 8 table/seed/snapshot resources, got {ddl_count}"

    print("\n==========================================================================")
    print("2. SIMULATED FUSION ORDERED ROLLBACK (DGT -> LEGACY policy_tags)")
    print("==========================================================================")
    sample_node = next(
        n
        for n in manifest["nodes"].values()
        if n.get("resource_type") == "model" and n.get("name") == "dim_customers"
    )
    sample_db = sample_node["database"]
    sample_schema = sample_node["schema"]
    sample_key = _extract_first_tag_key(sample_node["columns"]["email"]["data_governance_tags"])
    rollback_rel = _RelationStub("table", sample_db, sample_schema, "dim_customers")
    rollback_events, rollback_warnings = _simulate_persist_docs_order(
        env,
        rollback_rel,
        columns={
            "ssn": {
                "data_governance_tags": [],
                "policy_tags": [
                    f"projects/{sample_db}/locations/us/taxonomies/123/policyTags/456"
                ],
            },
            "email": {
                "data_governance_tags": [{"key": sample_key, "value": "email"}],
            },
        },
        flat_schema_paths=["ssn", "email"],
    )
    for idx, step in enumerate(rollback_events, 1):
        print(f"\nStep {idx}: {step}")
    assert not rollback_warnings, f"Unexpected rollback warnings: {rollback_warnings}"
    assert len(rollback_events) == 3
    assert "data_governance_tags=[]" in rollback_events[0]
    assert "adapter.update_columns" in rollback_events[1]
    assert f'("{sample_key}", "email")' in rollback_events[2]

    print("\n==========================================================================")
    print("3. FUSION FAST-FAIL VALIDATION GUARDS")
    print("==========================================================================")
    table_rel = _RelationStub("table", sample_db, sample_schema, "guard_demo")
    view_rel = _RelationStub("view", sample_db, sample_schema, "guard_view")
    mv_rel = _RelationStub("materialized_view", sample_db, sample_schema, "guard_mv")
    ext_rel = _RelationStub("external", sample_db, sample_schema, "guard_ext")
    guards = [
        ("VIEW with DGT", view_rel, {"email": {"data_governance_tags": [{"key": sample_key, "value": "email"}]}}, []),
        ("MATERIALIZED VIEW with DGT", mv_rel, {"email": {"data_governance_tags": [{"key": sample_key, "value": "email"}]}}, []),
        ("EXTERNAL TABLE with DGT", ext_rel, {"email": {"data_governance_tags": [{"key": sample_key, "value": "email"}]}}, []),
        ("STRUCT parent with DGT", table_rel, {"profile_metadata": {"data_governance_tags": [{"key": sample_key, "value": "public"}]}}, ["profile_metadata"]),
        ("Nested invalid key", table_rel, {"profile_metadata.country_code": {"data_governance_tags": [{"key": "missing_slash", "value": "public"}]}}, ["profile_metadata"]),
        ("Nested both policy_tags & DGT", table_rel, {"profile_metadata.country_code": {"policy_tags": ["projects/p/locations/us/taxonomies/1/policyTags/2"], "data_governance_tags": [{"key": sample_key, "value": "public"}]}}, ["profile_metadata"]),
        ("Both policy_tags & DGT", table_rel, {"email": {"policy_tags": ["projects/p/locations/us/taxonomies/1/policyTags/2"], "data_governance_tags": [{"key": sample_key, "value": "email"}]}}, []),
        ("Hierarchical slash value", table_rel, {"email": {"data_governance_tags": [{"key": sample_key, "value": "pii/email"}]}}, []),
        ("Invalid key (no slash)", table_rel, {"email": {"data_governance_tags": [{"key": "missing_slash", "value": "email"}]}}, []),
        ("Duplicate tag keys", table_rel, {"email": {"data_governance_tags": [{"key": sample_key, "value": "email"}, {"key": sample_key, "value": "ssn"}]}}, []),
        ("Legacy dict-map shape", table_rel, {"email": {"data_governance_tags": {sample_key: "email"}}}, []),
    ]
    for label, rel, cols, recs in guards:
        try:
            _render_ddl_for_node(env, rel, cols, record_columns=recs)
            raise AssertionError(f"Expected Fusion guard failure for: {label}")
        except _CompilerError as exc:
            print(f"  [BLOCKED - {label}] {exc}")

    for label, rel in [("VIEW", view_rel), ("MATERIALIZED VIEW", mv_rel), ("EXTERNAL", ext_rel)]:
        try:
            _simulate_persist_docs_order(
                env,
                rel,
                columns={"email": {"data_governance_tags": [{"key": sample_key, "value": "email"}]}},
                flat_schema_paths=["email"],
                persist_columns=False,
            )
            raise AssertionError(f"Expected guard failure without persist_docs.columns for: {label}")
        except _CompilerError as exc:
            print(f"  [BLOCKED without persist_docs - {label}] {exc}")

    print("\n==========================================================================")
    print("4. NESTED STRUCT, INCREMENTAL, PYTHON & DGT-ONLY BEHAVIOR")
    print("==========================================================================")
    nested_sql = _render_ddl_for_node(
        env,
        table_rel,
        {"identity.ssn": {"data_governance_tags": [{"key": sample_key, "value": "ssn"}]}},
        record_columns=["identity"],
    )
    assert nested_sql == "", f"Expected empty ALTER DDL for nested STRUCT leaf, got: {nested_sql!r}"
    print("  [OK] Valid nested STRUCT leaf skipped in ALTER COLUMN (applied in CREATE TABLE under contract)")

    _, no_contract_warnings = _simulate_persist_docs_order(
        env,
        table_rel,
        columns={"identity.ssn": {"data_governance_tags": [{"key": sample_key, "value": "ssn"}]}},
        flat_schema_paths=["identity.ssn"],
        contract_enforced=False,
    )
    assert len(no_contract_warnings) == 1 and "enforced contract" in no_contract_warnings[0], no_contract_warnings
    print(f"  [WARN - no contract] {no_contract_warnings[0]}")

    _, rebuild_warnings = _simulate_persist_docs_order(
        env,
        table_rel,
        columns={
            "identity.ssn": {"data_governance_tags": [{"key": sample_key, "value": "ssn"}]},
            "identity.old_ssn": {"data_governance_tags": []},
        },
        flat_schema_paths=["identity.ssn", "identity.old_ssn"],
        contract_enforced=True,
        table_rebuilt=True,
    )
    assert len(rebuild_warnings) == 0, rebuild_warnings
    print("  [OK - contracted table rebuild] Zero warnings for nested set AND nested clear")

    _, inc_warnings = _simulate_persist_docs_order(
        env,
        table_rel,
        columns={
            "identity.ssn": {"data_governance_tags": [{"key": sample_key, "value": "ssn"}]},
            "identity.old_ssn": {"data_governance_tags": []},
        },
        flat_schema_paths=["identity.ssn", "identity.old_ssn"],
        contract_enforced=True,
        table_rebuilt=False,
    )
    assert len(inc_warnings) == 2, inc_warnings
    assert any("incremental run" in w for w in inc_warnings), inc_warnings
    assert any("clearing `data_governance_tags`" in w for w in inc_warnings), inc_warnings
    print(f"  [WARN - incremental nested] {inc_warnings}")

    _, py_warnings = _simulate_persist_docs_order(
        env,
        table_rel,
        columns={"identity.ssn": {"data_governance_tags": [{"key": sample_key, "value": "ssn"}]}},
        flat_schema_paths=["identity.ssn"],
        contract_enforced=True,
        table_rebuilt=True,
        language="python",
    )
    assert len(py_warnings) == 1 and "Python models" in py_warnings[0], py_warnings
    print(f"  [WARN - python model] {py_warnings[0]}")

    dgt_only_events, _ = _simulate_persist_docs_order(
        env,
        table_rel,
        columns={
            "email": {
                "description": "",
                "data_governance_tags": [{"key": sample_key, "value": "email"}],
            }
        },
        flat_schema_paths=["email"],
    )
    assert len(dgt_only_events) == 1 and "SQL run_query" in dgt_only_events[0], dgt_only_events
    print("  [OK - DGT-only column] Skipped ADBC update_columns (external description preserved)")

    print("\nALL FUSION DDL, ROLLBACK, CONTRACT & GUARD CHECKS PASSED!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
