PYTHON ?= python3
ACTIONLINT ?= actionlint

.PHONY: test check actionlint

test:
	$(PYTHON) -m unittest discover -b

check: test
	git diff --check HEAD

actionlint:
	$(ACTIONLINT) .github/workflows/hunt.yml
