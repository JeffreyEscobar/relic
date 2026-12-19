.PHONY: install test lint tour serve demo-gif

install:
	python -m venv .venv && .venv/bin/pip install -e ".[dev]"

test:
	.venv/bin/pytest -q

lint:
	.venv/bin/ruff check src tests && .venv/bin/ruff format --check src tests && .venv/bin/mypy src

tour:
	.venv/bin/relic tour

serve:
	.venv/bin/relic serve --transport http

demo-gif:
	.venv/bin/pip install -q pillow
	.venv/bin/python scripts/termgif.py --out docs/demo.gif --title "relic tour" --prompt "relic tour" \
		--cols 104 --rows 36 -- .venv/bin/relic tour --pause 1.2
