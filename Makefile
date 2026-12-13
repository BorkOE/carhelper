.PHONY: sync check lint format test cov run ingest near deadlines status worker clean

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

cov:
	uv run pytest -q --cov=carhelper --cov-report=term-missing

run:
	uv run python -m carhelper

ingest:
	uv run python -m carhelper.cli ingest --report

near:
	uv run python -m carhelper.cli near --lat 55.602857 --lon 12.977609

deadlines:
	uv run python -m carhelper.cli deadline-table

status:
	uv run python -m carhelper.cli status

# One notification tick (the acceptance run); `make worker` without --once runs the loop.
worker:
	uv run python -m carhelper.worker --once

clean:
	rm -rf .pytest_cache .ruff_cache
	find . -name __pycache__ -type d -prune -exec rm -rf {} +
