{{
    config(
        materialized = "incremental",
        unique_key = "customer_id",
        incremental_strategy = "merge",
        on_schema_change = "append_new_columns",
    )
}}

-- Contract-enforced incremental model with nested STRUCT leaf tags and nested clear (`[]`).
-- Exercises:
--   1. First run / `--full-refresh`: applies nested DGT via CREATE TABLE with 0 warnings
--      (and clears `identity.old_email` via rebuild with 0 warnings).
--   2. Incremental merge run: strips DGT from ephemeral `__dbt_tmp`, preserves target tags,
--      and emits accurate incremental warnings for nested set and nested clear.

SELECT
    CAST(customer_id AS INT64) AS customer_id,
    STRUCT(
        CAST(ssn AS STRING) AS ssn,
        CAST(work_email AS STRING) AS old_email
    ) AS identity,
    CAST(updated_at AS TIMESTAMP) AS updated_at
FROM {{ ref('stg_customers') }}
{% if is_incremental() %}
WHERE updated_at >= (
    SELECT COALESCE(MAX(existing.updated_at), TIMESTAMP('1970-01-01 00:00:00 UTC'))
    FROM {{ this }} AS existing
)
{% endif %}
