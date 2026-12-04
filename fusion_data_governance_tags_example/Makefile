# dbt v2 / Fusion batched `ALTER TABLE` Data Governance Tags example.
# Shared targets & GCP helper live in ../common/make/common.mk.

FUSION_REPO ?= $(firstword $(wildcard ../dbt) $(wildcard ../../dbt) $(wildcard ../../../dbt) ../../dbt)
CORE_DBT ?= $(firstword \
  $(if $(VIRTUAL_ENV),$(wildcard $(VIRTUAL_ENV)/bin/dbt)) \
  $(wildcard .venv/bin/dbt) \
  $(wildcard ../.venv/bin/dbt) \
  $(wildcard ../../.venv/bin/dbt) \
  $(wildcard ../../../.venv/bin/dbt) \
  dbt)

# Prefer a locally built Fusion binary from FUSION_REPO; fall back to `dbt` on PATH.
DBT_FUSION_BIN ?= $(firstword $(wildcard $(FUSION_REPO)/target/release/dbt) $(wildcard $(FUSION_REPO)/target/debug/dbt) dbt)
DBT_BIN := $(DBT_FUSION_BIN)

EXAMPLE_MODE := fusion
DEFAULT_DATASET := dbt_fusion_dgt_example
DEFAULT_CLASS_KEY := dbt_fusion_dgt_class
DEFAULT_DOMAIN_KEY := dbt_fusion_dgt_domain
POLICY_PREFIX := dbt_fusion_dgt

include ../common/make/common.mk

.PHONY: help build-fusion build-fusion-debug test-fusion-rust preview-ddl test-e2e-edge-cases

help:
	@echo "dbt v2 / Fusion Binary: $(DBT_FUSION_BIN)"
	@echo "Shared package:         ../common (dbt_dgt_common)"
	@echo ""
	@echo "Configurable variables:"
	@echo "  PROJECT        BigQuery GCP project ID (or env GCP_PROJECT_ID)"
	@echo "  DATASET        BigQuery dataset name   (default: $(DEFAULT_DATASET))"
	@echo "  LOCATION       BigQuery location       (default: US)"
	@echo "  DGT_PARENT     Optional TagKey parent  (defaults to PROJECT; can be Org ID)"
	@echo "  CLASS_KEY      Classification TagKey   (default: $(DEFAULT_CLASS_KEY))"
	@echo "  DOMAIN_KEY     Domain TagKey           (default: $(DEFAULT_DOMAIN_KEY))"
	@echo "  GRANTEE        Optional IAM v3 URI for V2 Data Policies"
	@echo "  DBT_FUSION_BIN Override path to dbt v2 / Fusion binary"
	@echo ""
	@echo "Fusion Build & Verification Targets:"
	@echo "  make build-fusion         Build local Fusion release binary (cargo build --release -p dbt-sa-cli --bin dbt)"
	@echo "  make build-fusion-debug   Build local Fusion debug binary (faster compile)"
	@echo "  make test-fusion-rust     Run all Fusion Rust data_governance_tags test suites"
	@echo "  make preview-ddl          Render & validate exact Fusion ALTER TABLE DDL, rollback & guards offline"
	@echo "  make test-e2e-edge-cases  Run live BigQuery E2E tests for all dbt 2.0 DGT edge-case fixes"
	@echo ""
	@echo "GCP & dbt v2 / Fusion Execution Targets (from ../common/make/common.mk):"
	@echo "  make deps                 Install local ../common dbt package"
	@echo "  make setup-gcp            Provision DATA_GOVERNANCE Tag Keys/Values & dataset in GCP"
	@echo "  make setup-gcp-raw-access Provision tags + grant dbt runner leaf RAW_DATA_ACCESS_POLICY (email, ssn, public)"
	@echo "  make setup-gcp-masked     Provision tags + bind EMAIL_MASK, SHA256, and public raw access"
	@echo "  make compile | seed | run | snapshot | test | audit | all | verify-gcp | teardown-gcp"

build-fusion:
	cd "$(FUSION_REPO)" && cargo build --release -p dbt-sa-cli --bin dbt

build-fusion-debug:
	cd "$(FUSION_REPO)" && cargo build -p dbt-sa-cli --bin dbt

test-fusion-rust:
	cd "$(FUSION_REPO)" && cargo test -p dbt-schemas data_governance_tags
	cd "$(FUSION_REPO)" && cargo test -p dbt-schemas test_dbt_column_serialize_omits_none_and_normalizes_to_list
	cd "$(FUSION_REPO)" && cargo test -p dbt-state data_governance_tags
	cd "$(FUSION_REPO)" && cargo test -p dbt-parser data_governance_tags
	cd "$(FUSION_REPO)" && cargo test -p dbt-adapter --lib render_raw_columns_constraints
	cd "$(FUSION_REPO)" && cargo test -p dbt-adapter --lib update_columns
	cd "$(FUSION_REPO)" && cargo test -p dbt-adapter --lib test_format_top_level_columns
	cd "$(FUSION_REPO)" && cargo test -p dbt-adapter --lib render_struct_projection
	cd "$(FUSION_REPO)" && cargo test -p dbt-loader --test main data_governance_tags

# Renders exact Fusion ALTER TABLE DDL directly from $(FUSION_REPO)/.../adapters.sql
# using target/manifest.json (`dbt parse` is 100% offline and needs no GCP auth).
preview-ddl:
	@if [ -x "$(DBT_FUSION_BIN)" ] || command -v "$(DBT_FUSION_BIN)" >/dev/null 2>&1; then \
		if [ ! -e "dbt_packages/dbt_dgt_common" ]; then $(DBT_ENV) $(DBT_FUSION_BIN) deps $(DBT_FLAGS); fi; \
		$(DBT_ENV) $(DBT_FUSION_BIN) parse $(DBT_FLAGS); \
	else \
		if [ ! -e "dbt_packages/dbt_dgt_common" ]; then $(DBT_ENV) $(CORE_DBT) deps $(DBT_FLAGS) --no-use-colors -q; fi; \
		$(DBT_ENV) $(CORE_DBT) parse $(DBT_FLAGS) --no-use-colors -q; \
	fi
	$(PYTHON) scripts/preview_fusion_ddl.py \
		--manifest target/manifest.json \
		--adapters-sql "$(FUSION_REPO)/crates/dbt-loader/src/dbt_macro_assets/dbt-bigquery/macros/adapters.sql"

test-e2e-edge-cases: ensure-deps
	$(PYTHON) scripts/test_fusion_edge_cases_e2e.py \
		--dbt-bin "$(DBT_FUSION_BIN)" \
		--project "$(PROJECT)" \
		--dataset "$(DATASET)" \
		--location "$(LOCATION)" \
		$(if $(DGT_PARENT),--tag-parent "$(DGT_PARENT)",) \
		--class-key "$(CLASS_KEY)" \
		--domain-key "$(DOMAIN_KEY)" \
		--adapters-sql "$(FUSION_REPO)/crates/dbt-loader/src/dbt_macro_assets/dbt-bigquery/macros/adapters.sql"
