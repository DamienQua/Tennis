"""Rejoue les rencontres des fiches de janvier 2023 avec les archives pré-match."""

import asyncio
from pathlib import Path
import sys
from zipfile import BadZipFile

import openpyxl

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backtest.archive_snapshot import ArchiveSnapshot
from backtest.backtest_engine import BacktestEngine, print_backtest_summary
from backtest.historical_odds import HistoricalOddsProvider
from backtest.point_in_time_stats import PointInTimeStats


def _read_pair(filepath: Path):
    """Les anciennes fiches ne servent que de liste de rencontres, jamais de source de cotes."""
    workbook = openpyxl.load_workbook(filepath, data_only=True, read_only=True)
    try:
        cells = next(workbook.active.iter_rows(min_row=1, max_row=1, min_col=2, max_col=3,
                                               values_only=True), ())
        if len(cells) == 2 and all(isinstance(name, str) and name.strip() for name in cells):
            return tuple(name.strip() for name in cells)
        return None
    finally:
        workbook.close()


async def consolidate_january(
    strategy_mode: str = "alpha_5_plus", *, base_dir: str = "Matchs/2023/January",
    data_dir: str = "backtest/data", output_dir: str = "backtest/results",
):
    """Reconstruit les entrées aux dates des archives, sans appel réseau."""
    snapshot = ArchiveSnapshot.capture(data_dir, output_dir, ("atp", "wta"), 2023)
    engine = BacktestEngine(HistoricalOddsProvider(str(snapshot.directory)),
                            strategy_mode=strategy_mode, output_dir=output_dir)
    stats = {c: PointInTimeStats(snapshot.load(c)) for c in ("atp", "wta")}
    files = sorted(Path(base_dir).glob("*/*.xlsx"))
    for filepath in files:
        tournament = filepath.parent.name.replace("_", " ")
        gender = "wta" if "wta" in tournament.lower() else "atp"
        try:
            pair = _read_pair(filepath)
        except (OSError, BadZipFile, openpyxl.utils.exceptions.InvalidFileException) as exc:
            print(f"Fiche illisible : {filepath} ({exc})")
            continue
        if pair:
            # La date du nom de fichier est celle de création, pas celle du match.
            engine.process_archive_fixture(str(filepath), *pair, tournament, 2023, gender, stats[gender])
    summary = engine.evaluator.get_summary()
    path = engine.export_summary("january_2023_consolidated_backtest.xlsx", snapshot=snapshot)
    print(f"{len(engine.results)} rencontres identifiées sans ambiguïté pour {len(files)} fiches.")
    print_backtest_summary(summary, len(engine.results), path, "BILAN CONSOLIDÉ - JANVIER 2023")
    return summary


if __name__ == "__main__":
    asyncio.run(consolidate_january())
