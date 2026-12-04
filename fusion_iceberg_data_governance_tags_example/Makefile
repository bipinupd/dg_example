# dbt v2 / Fusion BigLake Managed Apache Iceberg + Data Governance Tags example.
# Shared targets & GCP helper live in ../common/make/common.mk.

FUSION_REPO ?= $(firstword $(wildcard ../dbt) $(wildcard ../../dbt) $(wildcard ../../../dbt) ../../dbt)
DBT_FUSION_BIN ?= $(firstword $(wildcard $(FUSION_REPO)/target/release/dbt) $(wildcard $(FUSION_REPO)/target/debug/dbt) dbt)
DBT_BIN := $(DBT_FUSION_BIN)

EXAMPLE_MODE := fusion_iceberg
DEFAULT_DATASET := dbt_fusion_dgt_iceberg_example
DEFAULT_CLASS_KEY := dbt_fusion_dgt_class
DEFAULT_DOMAIN_KEY := dbt_fusion_dgt_domain
POLICY_PREFIX := dbt_fusion_dgt_iceberg

# Default location matches the GCS bucket & BigQuery Cloud Resource Connection.
LOCATION ?= $(or $(BQ_LOCATION),us-east4)
EXTERNAL_VOLUME ?= $(ICEBERG_EXTERNAL_VOLUME)
CONNECTION_ID ?= $(ICEBERG_CONNECTION_ID)
BASE_LOCATION_ROOT ?= $(or $(ICEBERG_BASE_LOCATION_ROOT),dbt_fusion_dgt_iceberg)

include ../common/make/common.mk

# Extend shared DBT_ENV with Iceberg catalog variables consumed by catalogs.yml.
DBT_ENV += ICEBERG_EXTERNAL_VOLUME="$(EXTERNAL_VOLUME)" \
           ICEBERG_CONNECTION_ID="$(CONNECTION_ID)" \
           ICEBERG_BASE_LOCATION_ROOT="$(BASE_LOCATION_ROOT)"

.PHONY: help test-iceberg-e2e

help:
	@echo "dbt v2 / Fusion Binary: $(DBT_FUSION_BIN)"
	@echo "Shared package:         ../common (dbt_dgt_common)"
	@echo ""
	@echo "Required Iceberg variables:"
	@echo "  PROJECT            BigQuery GCP project ID (or env GCP_PROJECT_ID)"
	@echo "  EXTERNAL_VOLUME    GCS bucket URI (e.g. gs://my-lakehouse-warehouse, or env ICEBERG_EXTERNAL_VOLUME)"
	@echo "  CONNECTION_ID      BigQuery Cloud Resource Connection ID (or env ICEBERG_CONNECTION_ID)"
	@echo ""
	@echo "Optional variables:"
	@echo "  DATASET            BigQuery dataset name   (default: $(DEFAULT_DATASET))"
	@echo "  LOCATION           BigQuery/GCS location   (default: us-east4)"
	@echo "  BASE_LOCATION_ROOT GCS prefix in bucket    (default: dbt_fusion_dgt_iceberg)"
	@echo "  DGT_PARENT         Optional TagKey parent  (defaults to PROJECT; can be Org ID)"
	@echo "  CLASS_KEY          Classification TagKey   (default: $(DEFAULT_CLASS_KEY))"
	@echo "  DOMAIN_KEY         Domain TagKey           (default: $(DEFAULT_DOMAIN_KEY))"
	@echo "  DBT_FUSION_BIN     Override path to dbt v2 / Fusion binary"
	@echo ""
	@echo "Targets:"
	@echo "  make deps             Install local ../common dbt package"
	@echo "  make setup-gcp        Provision DATA_GOVERNANCE Tag Keys/Values & dataset in GCP"
	@echo "  make all              Run seed -> run -> snapshot -> test -> audit"
	@echo "  make verify-gcp       Verify all expected native + Iceberg DGTs in INFORMATION_SCHEMA"
	@echo "  make test-iceberg-e2e Run full live BigQuery Iceberg + DGT E2E verification suite"
	@echo "  make teardown-gcp     Detach tags and remove example dataset"

test-iceberg-e2e: ensure-deps
	$(PYTHON) scripts/test_fusion_iceberg_e2e.py \
		--dbt-bin "$(DBT_FUSION_BIN)" \
		--project "$(PROJECT)" \
		--dataset "$(DATASET)" \
		--location "$(LOCATION)" \
		--external-volume "$(EXTERNAL_VOLUME)" \
		--connection-id "$(CONNECTION_ID)" \
		--base-location-root "$(BASE_LOCATION_ROOT)" \
		$(if $(DGT_PARENT),--tag-parent "$(DGT_PARENT)",) \
		--class-key "$(CLASS_KEY)" \
		--domain-key "$(DOMAIN_KEY)"
