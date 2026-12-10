PYTHON ?= python3

.PHONY: test failover stale suite assets server clean

test:
	$(PYTHON) -m pytest

failover:
	$(PYTHON) -m experiments.failover --mode both

stale:
	$(PYTHON) -m experiments.stale_submit

suite:
	mkdir -p results
	$(PYTHON) -m experiments.run_suite --experiments e1,e2,e3,e4,e5 --tasks 32 --total 50 --ttl-ms 3000 --reps 2 --fault-reps 2 --kill-points 1,10,25,40,49 --ttls 1000,2000,3000,5000 --pause-after 25 --board-kill-after 25 --timeout 90 --out-dir results

assets:
	$(PYTHON) -m experiments.export_report

server:
	mkdir -p build
	$(PYTHON) -m agentboard.server --db build/board.db --port 7100

clean:
	rm -rf build .pytest_cache
	find . -name __pycache__ -type d -prune -exec rm -rf {} +
