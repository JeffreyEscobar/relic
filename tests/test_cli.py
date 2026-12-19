from __future__ import annotations

from pathlib import Path

from typer.testing import CliRunner

from relic.cli import app


def test_tour_shows_every_guardrail(db_path: Path) -> None:
    res = CliRunner().invoke(app, ["tour", "--db", str(db_path)])
    assert res.exit_code == 0, res.output
    assert res.output.count("refused") >= 4
    assert "allowed  " not in res.output  # the verdict column, not the error text
    assert "OH" in res.output


def test_seed_writes_a_database(tmp_path: Path) -> None:
    target = tmp_path / "x.db"
    res = CliRunner().invoke(app, ["seed", "--db", str(target)])
    assert res.exit_code == 0 and target.exists()
