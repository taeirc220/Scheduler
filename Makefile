# Same targets as tasks.ps1 (Windows). Run inside an activated Python 3.12 virtualenv.
PY ?= python

.PHONY: install dev test lint

install:
	$(PY) -m pip install -e ".[dev]"
	npm --prefix frontend install

# Backend on :8000 and Vite on :5173 (Vite proxies /api to the backend)
dev:
	(trap 'kill 0' INT TERM EXIT; \
	 $(PY) -m uvicorn scheduler.main:app --app-dir backend --reload --port 8000 & \
	 npm --prefix frontend run dev & \
	 wait)

test:
	$(PY) -m pytest

lint:
	$(PY) -m ruff check .
	npm --prefix frontend run lint
	npm --prefix frontend run build
