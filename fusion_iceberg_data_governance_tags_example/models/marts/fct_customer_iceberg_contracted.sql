{{
    config(
        materialized = "table",
        catalog_name = "biglake_iceberg",
    )
}}

-- Contract-enforced BigLake Managed Apache Iceberg table (`table_format='ICEBERG'`,
-- `file_format='PARQUET'`) exercising top-level + multi-level nested STRUCT and
-- ARRAY<STRUCT> / ARRAY<RECORD> leaf Data Governance Tags rendered directly in
-- `CREATE TABLE` DDL under `contract: {enforced: true}`, including mixed-case YAML
-- paths, contracted nested `[]` clear with zero warnings, and a DGT-only column.

WITH customer_order_events AS (
    SELECT
        customer_id,
        ARRAY_AGG(
            STRUCT(
                CAST(order_id AS INT64) AS order_id,
                STRUCT(CAST(actor_email AS STRING) AS email) AS actor,
                CAST(amount_usd AS FLOAT64) AS amount_usd
            )
            ORDER BY order_id
        ) AS order_events,
        ARRAY_AGG(
            STRUCT(
                CONCAT('SKU-', CAST(order_id AS STRING)) AS sku,
                STRUCT(CAST(actor_email AS STRING) AS email) AS buyer
            )
            ORDER BY order_id
        ) AS items
    FROM {{ ref('stg_orders') }}
    GROUP BY customer_id
)

SELECT
    CAST(c.customer_id AS INT64) AS customer_id,
    CAST(c.email AS STRING) AS email,
    CAST(c.loyalty_tier AS STRING) AS loyalty_tier,
    STRUCT(
        STRUCT(
            CAST(c.email AS STRING) AS email,
            CAST(c.ssn AS STRING) AS ssn,
            CAST(c.country_code AS STRING) AS country_code,
            CAST(CONCAT('Tier: ', COALESCE(c.loyalty_tier, 'Unknown')) AS STRING) AS legacy_note
        ) AS contact,
        COALESCE(
            e.items,
            ARRAY<STRUCT<sku STRING, buyer STRUCT<email STRING>>>[]
        ) AS items
    ) AS Profile,
    COALESCE(
        e.order_events,
        ARRAY<STRUCT<order_id INT64, actor STRUCT<email STRING>, amount_usd FLOAT64>>[]
    ) AS order_events,
    CAST(c.work_email AS STRING) AS dgt_only_email
FROM {{ ref('stg_customers') }} AS c
LEFT JOIN customer_order_events AS e
    ON c.customer_id = e.customer_id
