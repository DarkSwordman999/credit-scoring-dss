PYTHON ?= python3

.PHONY: reproduce reproduce-contracts
reproduce:
	$(PYTHON) tools/reproduce.py

reproduce-contracts:
	$(PYTHON) tools/reproduce.py --contracts

.PHONY: reproduce-train
reproduce-train:
	@test "$(CONFIRM_REAL)" = 1 || (echo "Authorised real-data confirmation required (CONFIRM_REAL=1)"; exit 2)
	cd research && "$(PYTHON)" -m ml.local_baseline --csv "$(CSV)" --metadata "$(METADATA)" --plan "$(PLAN)" --expected-plan-sha256 "$(PLAN_SHA256)" --output "$(OUTPUT)" --confirm-authorized-real-data
