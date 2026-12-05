"""Effectifs de surface disponibles avant le jour du match dans les archives 2022–2026."""

from bisect import bisect_left
from pathlib import Path

import pandas as pd

from backtest.point_in_time_stats import PointInTimeStats
from utils.helpers import normalize_surface


def build_surface_counts(data_dir) -> pd.DataFrame:
    """Renvoie une ligne par rencontre (forfaits compris), sans compter le jour courant."""
    records = []
    for circuit in ("atp", "wta"):
        history = pd.concat(
            [pd.read_excel(Path(data_dir) / f"{circuit}_{year}.xlsx") for year in range(2022, 2027)],
            ignore_index=True,
        )
        # L'index Elo conserve une date par rencontre jouée, jamais pour un walkover.
        index = PointInTimeStats(history).elo_dates
        for row in history.itertuples(index=False):
            day = pd.Timestamp(row.Date).normalize()
            surface = normalize_surface(row.Surface)
            counts = [
                bisect_left(index.get(player.strip().lower(), {}).get(surface, ()), day)
                for player in (row.Winner, row.Loser)
            ]
            records.append((circuit, day.date().isoformat(), row.Tournament, row.Winner,
                            row.Loser, *counts))

    keys = ["circuit", "date", "tournament", "winner", "loser"]
    result = pd.DataFrame(records, columns=[*keys, "n_w", "n_l"])
    if result[keys].isna().any().any() or result.duplicated(keys).any():
        raise ValueError("Clé de rencontre incomplète ou dupliquée dans les archives.")
    return result
