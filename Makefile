.PHONY: all check fmt lint tc run test docs clean

all: fmt lint tc
check: lint tc

fmt:
	uv run ruff format

lint:
	uv run ruff check

tc:
	uv run ty check
	uv run mypy -p shooter -p axon -p axonkit

run:
	uv run shooter

test:
	uv run shooter --arduino-backend=mock --camera-backend=mock --data-backend=mock

docs:
	uv run pdoc shooter axon axonkit

clean:
	rm -rf .mypy_cache/ .ruff_cache/
	find packages -type d -name __pycache__ -exec rm -rf {} +
