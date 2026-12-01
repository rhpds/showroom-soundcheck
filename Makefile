.PHONY: lint lint-backend lint-frontend format format-backend format-frontend \
	format-check format-check-backend format-check-frontend test test-backend check

# Prefer backend/.venv (the usual local setup) over whatever `python3` resolves
# to, which generally has no ruff installed. Override with `make RUFF=... lint`.
RUFF := $(shell if [ -x backend/.venv/bin/ruff ]; then echo ../backend/.venv/bin/ruff; else echo "python3 -m ruff"; fi)
PYTEST := $(shell if [ -x backend/.venv/bin/python ]; then echo ../backend/.venv/bin/python; else echo python3; fi)

lint: lint-backend lint-frontend

# Scope matches .github/workflows/lint.yaml, which runs ruff over all of
# backend/ -- linting only soundcheck/ here would leave tests/ unchecked
# locally and let CI fail on code that `make check` just passed.
lint-backend:
	cd backend && $(RUFF) check .

# `npm run <script>` (not `npx <tool>`) so these match the scripts CI runs,
# and so a missing node_modules fails with the hint below instead of npx
# silently fetching a different version of the tool from the network.
lint-frontend: frontend/node_modules
	cd frontend && npm run lint
	cd frontend && npm run check

format: format-backend format-frontend

format-backend:
	cd backend && $(RUFF) format .

format-frontend: frontend/node_modules
	cd frontend && npm run format

format-check: format-check-backend format-check-frontend

format-check-backend:
	cd backend && $(RUFF) format --check .

format-check-frontend: frontend/node_modules
	cd frontend && npm run format:check

frontend/node_modules:
	@echo "frontend/node_modules is missing -- run 'cd frontend && npm ci' first." >&2
	@exit 1

test: test-backend

test-backend:
	cd backend && $(PYTEST) -m pytest

check: lint format-check test
