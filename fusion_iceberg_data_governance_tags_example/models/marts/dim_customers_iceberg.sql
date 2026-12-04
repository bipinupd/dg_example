{{
    config(
        materialized = "table",
        catalog_name = "biglake_iceberg",
    )
}}

-- BigLake Managed Apache Iceberg table (`table_format='ICEBERG'`, `file_format='PARQUET'`)
-- demonstrating top-level Data Governance Tags + explicit clear (`[]`) persisted via
-- dbt v2 / Fusion's batched `ALTER TABLE ... ALTER COLUMN` DDL, alongside a described-only
-- parent STRUCT (`profile_metadata`).

WITH order_rollups AS (
    SELECT
        customer_id,
        COUNT(*) AS total_orders,
        COALESCE(SUM(CASE WHEN LOWER(status) = 'completed' THEN amount_usd ELSE 0 END), 0) AS lifetime_spend_usd
    FROM {{ ref('stg_orders') }}
    GROUP BY customer_id
)

SELECT
    c.customer_id,
    c.full_name,
    c.email,
    c.ssn,
    c.loyalty_tier,
    c.annual_income_usd,
    COALESCE(o.lifetime_spend_usd, CAST(0 AS NUMERIC)) AS lifetime_spend_usd,
    CONCAT('Tier: ', COALESCE(c.loyalty_tier, 'Unknown')) AS public_display_note,
    STRUCT(
        c.country_code AS country_code,
        c.loyalty_tier AS loyalty_tier,
        COALESCE(o.total_orders, 0) AS total_orders
    ) AS profile_metadata,
    c.updated_at
FROM {{ ref('stg_customers') }} AS c
LEFT JOIN order_rollups AS o
    ON c.customer_id = o.customer_id
