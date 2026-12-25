PYTHON ?= python3
PYTEST ?= $(PYTHON) -m pytest
export PYTHONPATH := src
# The pinned collection of requirements.yml, installed into the checkout by make setup.
export ANSIBLE_COLLECTIONS_PATH := $(CURDIR)/.ansible/collections

.DEFAULT_GOAL := verify

.PHONY: setup constraints run architecture format lint test integration verify e2e release-verify install-station

# The station's controller stack (constraints.txt, requirements.yml) plus the test tools. pip runs without
# PYTHONPATH=src: it would take src/vpsmith.egg-info for the installed copy and keep the old version's metadata.
setup:
	env -u PYTHONPATH $(PYTHON) -m pip install -c constraints.txt -e '.[station,test]'
	ansible-galaxy collection install --no-deps -r requirements.yml -p .ansible/collections

# Re-resolve the runtime dependencies within the ranges of pyproject.toml and pin them exactly.
constraints:
	@venv=$$(mktemp -d) && trap 'rm -rf "$$venv"' EXIT && $(PYTHON) -m venv "$$venv" && \
		"$$venv/bin/pip" install -q --disable-pip-version-check -e '.[station]' && \
		{ echo '# Exact runtime dependencies of a station install (make constraints).'; \
		  "$$venv/bin/pip" freeze --exclude-editable --exclude vpsmith; } > constraints.txt
	@cat constraints.txt

run:
	VPSMITH_DATA_DIR=$(CURDIR)/.vpsmith $(PYTHON) -m flask --app 'vpsmith.studio:create_app' run --host 127.0.0.1 --port 8080 --no-reload

architecture:
	$(PYTHON) scripts/check_architecture.py

format:
	$(PYTHON) -m ruff format src scripts tests

lint:
	$(PYTHON) -m compileall -q src tests
	$(PYTHON) -m ruff check src scripts
	$(PYTHON) -m ruff format --check src scripts tests

test:
	$(PYTEST) tests/unit tests/contracts tests/http tests/architecture -q

integration:
	$(PYTEST) tests/integration -q

verify: architecture lint test

e2e:
	$(PYTEST) tests/acceptance -q

release-verify: verify integration e2e

install-station:
	deploy/vpsmith install
