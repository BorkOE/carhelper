.PHONY: sync check lint format test run ingest near status clean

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

ingest:
	uv run python -m carhelper.cli ingest --report

near:
	uv run python -m carhelper.cli near --lat 55.602857 --lon 12.977609

status:
	uv run python -m carhelper.cli status

clean:
	rm -rf .pytest_cache .ruff_cache
	find . -name __pycache__ -type d -prune -exec rm -rf {} +
