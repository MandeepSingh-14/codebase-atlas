.PHONY: install run lint fmt test evals check docker
install:
	uv sync
run:
	uv run uvicorn codemap.api:app --reload --port 8000
lint:
	uv run ruff check . && uv run ruff format --check .
fmt:
	uv run ruff check --fix . && uv run ruff format .
test:
	uv run pytest -q
evals:
	uv run python evals/run_evals.py
check: lint test evals
docker:
	docker build -t codebase-cartographer .
