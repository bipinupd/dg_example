{{
    config(
        materialized = "incremental",
        unique_key = "customer_id",
        incremental_strategy = "merge",
        persist_docs = {"relation": false, "columns": true},
    )
}}

-- Incremental model with a DGT-only column (`email` has no `description:` in schema.yml).
-- Exercises Fix #9: dbt Fusion skips ADBC `update_columns` for DGT-only columns so any
-- externally managed BigQuery column description is preserved across incremental runs.

SELECT
    CAST(customer_id AS INT64) AS customer_id,
    CAST(email AS STRING) AS email,
    CAST(updated_at AS TIMESTAMP) AS updated_at
FROM {{ ref('stg_customers') }}
{% if is_incremental() %}
WHERE updated_at >= (
    SELECT COALESCE(MAX(existing.updated_at), TIMESTAMP('1970-01-01 00:00:00 UTC'))
    FROM {{ this }} AS existing
)
{% endif %}
