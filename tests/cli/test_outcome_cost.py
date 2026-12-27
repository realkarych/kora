import shutil
from pathlib import Path

from kora.ir.cost import MAX_MONEY
from tests.cli.test_outcome_pilot import EXAMPLE, read, save, snapshot


def test_journal_accepts_the_full_kora_price_without_rounding(tmp_path: Path) -> None:
    directory = shutil.copytree(EXAMPLE / "sample", tmp_path / "journal")
    path = directory / "runs.csv"
    rows = read(path)
    run = next(row for row in rows if row["task"] == "issue113")
    run["known_usd"] = str(MAX_MONEY)
    save(path, rows)

    report = snapshot(directory)

    assert report["tasks"]["issue113"]["known_usd"] == str(MAX_MONEY)
    assert report["usual"]["known_usd"] == "100000000000019.9999999999"
    assert report["usual"]["within_budget"] is False
