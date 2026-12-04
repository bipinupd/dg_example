# BigQuery Managed Apache Iceberg + Data Governance Tags (`dbt v2 / Fusion`)

This project demonstrates **BigQuery column-level Data Governance Tags** on
**BigLake Managed Apache Iceberg tables** (`table_format='ICEBERG'`,
`file_format='PARQUET'`) built with **dbt v2 / Fusion** via [`catalogs.yml`](./catalogs.yml).

## What It Demonstrates

1. **`dim_customers_iceberg`** (`table`, `catalog_name: biglake_iceberg`, `persist_docs.columns: true`)
   - Top-level PII & finance Data Governance Tags (`email`, `ssn`, `loyalty_tier`, `annual_income_usd`, `lifetime_spend_usd`) plus explicit tag clearing (`public_display_note: []`) persisted via Fusion's batched `ALTER TABLE ... ALTER COLUMN` DDL on a Parquet-backed Iceberg table.
   - Described-only parent `STRUCT` (`profile_metadata`).
2. **`fct_customer_iceberg_contracted`** (`table`, `catalog_name: biglake_iceberg`, `contract: {enforced: true}`)
   - Top-level and multi-level nested `STRUCT`, `ARRAY<STRUCT>`, and `ARRAY<RECORD>` leaf Data Governance Tags (`Profile.contact.email`, `Profile.contact.ssn` with `NOT NULL`, `Profile.items.buyer.email`, `order_events.actor.email`, `order_events.amount_usd`), mixed-case YAML paths, and contracted nested `[]` clear (`Profile.contact.legacy_note`) rendered directly in `CREATE TABLE` DDL with **zero warnings**.
3. **`fct_customer_iceberg_incremental`** (`incremental` `merge`, `catalog_name: biglake_iceberg`, `persist_docs.columns: true`)
   - Incremental `MERGE` on a BigLake Iceberg table preserving top-level Data Governance Tags, explicit `[]` clear, and externally managed BigQuery column descriptions on DGT-only columns (`dgt_only_email`).

## Prerequisites

- A GCS bucket in the same region as your BigQuery dataset (e.g. `us-east4`).
- A BigQuery Cloud Resource Connection (`CLOUD_RESOURCE`) in that region whose service account holds `roles/storage.objectAdmin` on the GCS bucket.
- A compiled dbt v2 / Fusion binary (`DBT_FUSION_BIN`).

## Quick Start

```bash
export GCP_PROJECT_ID=your-gcp-project-id
export BQ_DATASET=dbt_fusion_dgt_iceberg_example
export BQ_LOCATION=us-east4
export ICEBERG_EXTERNAL_VOLUME=gs://your-iceberg-bucket
export ICEBERG_CONNECTION_ID=your-gcp-project-id.us-east4.your_connection
export DBT_FUSION_BIN=/path/to/dbt

# 1. Install ../common package and ensure Data Governance Tags + dataset exist
make deps setup-gcp

# 2. Build all native staging + BigLake Managed Iceberg models, test, and audit
make all

# 3. Verify all expected column governance tags in INFORMATION_SCHEMA.COLUMN_FIELD_PATHS
make verify-gcp

# 4. Run full live BigQuery Iceberg + DGT E2E verification suite
make test-iceberg-e2e
```
