PYTHON ?= python3

.PHONY: test failover stale server clean

test:
	$(PYTHON) -m pytest

failover:
	$(PYTHON) -m experiments.failover --mode both

stale:
	$(PYTHON) -m experiments.stale_submit

server:
	mkdir -p build
	$(PYTHON) -m agentboard.server --db build/board.db --port 7100

clean:
	rm -rf build .pytest_cache
	find . -name __pycache__ -type d -prune -exec rm -rf {} +
