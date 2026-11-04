# Same targets as tasks.ps1 (Windows). Run inside an activated Python 3.12 virtualenv.
PY ?= python

.PHONY: install dev test lint

install:
	$(PY) -m pip install -e ".[dev]"
	npm --prefix frontend install

# Backend on :8000 and Vite on :5173 (Vite proxies /api to the backend). `kill 0` on exit
# kills the whole process group, not just one PID, so --reload's own child processes are
# cleaned up too (unlike tasks.ps1's Windows equivalent, which tracks a single PID directly --
# see its comment for why --reload was dropped there specifically).
dev:
	(trap 'kill 0' INT TERM EXIT; \
	 $(PY) -m uvicorn scheduler.main:app --app-dir backend --reload --port 8000 & \
	 for i in $$(seq 1 30); do \
	   curl -sf http://127.0.0.1:8000/api/health >/dev/null 2>&1 && break; \
	   sleep 0.5; \
	 done; \
	 curl -sf http://127.0.0.1:8000/api/health >/dev/null 2>&1 || { \
	   echo "Backend did not respond on :8000 within 15s -- check for a port conflict" >&2; \
	   exit 1; \
	 }; \
	 npm --prefix frontend run dev & \
	 wait)

test:
	$(PY) -m pytest

lint:
	$(PY) -m ruff check .
	npm --prefix frontend run lint
	npm --prefix frontend run build
