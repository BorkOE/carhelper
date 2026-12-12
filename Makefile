.PHONY: sync check lint format test run clean

sync:
	uv sync

check: lint test

lint:
	uv run ruff check .
	uv run ruff format --check .

format:
	uv run ruff format .

test:
	uv run pytest -q

run:
	uv run python -m carhelper

clean:
	rm -rf .pytest_cache .ruff_cache
	find . -name __pycache__ -type d -prune -exec rm -rf {} +
