PYTHON ?= python3

.PHONY: reproduce reproduce-contracts
reproduce:
	$(PYTHON) tools/reproduce.py

reproduce-contracts:
	$(PYTHON) tools/reproduce.py --contracts
