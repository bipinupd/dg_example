{{
    config(
        materialized = "incremental",
        catalog_name = "biglake_iceberg",
        unique_key = "customer_id",
        incremental_strategy = "merge",
    )
}}

-- Incremental BigLake Managed Apache Iceberg table (`MERGE` strategy) with
-- top-level PII Data Governance Tags, explicit clear (`[]`), and a DGT-only
-- column (`dgt_only_email`, no `description:` in YAML) verifying that external
-- BigQuery column descriptions survive incremental merges on Iceberg tables.

WITH latest_orders AS (
    SELECT
        customer_id,
        ARRAY_AGG(actor_email ORDER BY order_date DESC, order_id DESC LIMIT 1)[SAFE_OFFSET(0)] AS latest_actor_email
    FROM {{ ref('stg_orders') }}
    GROUP BY customer_id
)

SELECT
    c.customer_id,
    c.email AS primary_email,
    c.ssn,
    o.latest_actor_email,
    CONCAT('Tier: ', COALESCE(c.loyalty_tier, 'Unknown')) AS public_display_note,
    c.work_email AS dgt_only_email,
    c.updated_at
FROM {{ ref('stg_customers') }} AS c
LEFT JOIN latest_orders AS o
    ON c.customer_id = o.customer_id
{% if is_incremental() %}
WHERE c.updated_at >= (
    SELECT COALESCE(MAX(existing.updated_at), TIMESTAMP('1970-01-01 00:00:00 UTC'))
    FROM {{ this }} AS existing
)
{% endif %}
