"""Backtester historique chronologiquement pur aligné sur analysis.compare_players."""

import logging
import os
from typing import Any, Dict, List, Optional, Tuple
import pandas as pd
from backtest.archive_match import build_archive_match
from backtest.archive_snapshot import ArchiveSnapshot
from backtest.point_in_time_stats import PointInTimeStats
from backtest.strategy_evaluator import StrategyEvaluator
from core.models import MatchAnalysisData

logger = logging.getLogger(__name__)


class PointInTimeBacktester:
    """Exécute des simulations historiques sans biais temporel avec le modèle de production."""

    def __init__(
        self,
        data_dir: str = "backtest/data",
        evaluator: Optional[StrategyEvaluator] = None,
        output_dir: str = "backtest/results",
        strategy_mode: str = "alpha_5_plus",
        weights_override: Optional[Dict[str, float]] = None,
    ) -> None:
        self.data_dir = data_dir
        self.evaluator = evaluator or StrategyEvaluator()
        self.output_dir = output_dir
        self.strategy_mode = strategy_mode
        self.weights_override = weights_override
        os.makedirs(self.output_dir, exist_ok=True)
        self.records: List[Dict[str, Any]] = []

    def run_backtest_for_year(
        self, year: int, gender: str, elo_data: str = ""
    ) -> Dict[str, Any]:
        """Exécute le backtest point-in-time sur une saison complète (zéro look-ahead bias)."""
        if elo_data:
            logger.info(
                "Paramètre elo_data ignoré en mode point-in-time pour éviter tout look-ahead bias."
            )
        snapshot = ArchiveSnapshot.capture(self.data_dir, self.output_dir, (gender,), year)
        combined_df = snapshot.load(gender)
        if combined_df.empty or not (snapshot.directory / f"{gender}_{year}.xlsx").exists():
            return {"error": "Dataset empty or missing"}

        stats_engine = PointInTimeStats(combined_df)
        target_df = combined_df[
            (combined_df["archive_season"] == year) & (combined_df["Comment"] == "Completed")
        ]

        logger.info(
            "Running Point-in-Time backtest (%s) for %s %d (%d matches)...",
            self.strategy_mode,
            gender.upper(),
            year,
            len(target_df),
        )

        for _, row in target_df.iterrows():
            self._process_single_row(row, stats_engine)

        summary = self.evaluator.get_summary()
        filename = f"point_in_time_{gender}_{year}_{self.strategy_mode}_backtest.xlsx"
        self._export_results(filename, summary, snapshot)
        return summary

    def _build_point_in_time_match(
        self, row: pd.Series, stats_engine: PointInTimeStats
    ) -> Tuple[MatchAnalysisData, pd.Timestamp]:
        match = build_archive_match(row, stats_engine, weights_override=self.weights_override)
        return match, pd.Timestamp(row["Date"])

    def _evaluate_match(self, match_obj: MatchAnalysisData) -> Tuple[str, Any]:
        pa, pb = match_obj.player_a, match_obj.player_b
        if not (pa.data_sources and pb.data_sources):
            return "Données historiques insuffisantes", None
        if self.strategy_mode == "alpha_5_plus":
            bet = self.evaluator.evaluate_match_alpha_5_plus(
                pa.name,
                pb.name,
                match_obj.tournament,
                pa.model_odds,
                pb.model_odds,
                pa.book_odds,
                pb.book_odds,
                pa.elo,
                pb.elo,
                pa.name,
            )
            return (f"ALPHA 5+ ({bet.bet_on})" if bet else "PAS OK"), bet

        bet = self.evaluator.evaluate_match_confluence(
            pa.name,
            pb.name,
            match_obj.tournament,
            pa.model_odds,
            pb.model_odds,
            pa.book_odds,
            pb.book_odds,
            pa.elo,
            pb.elo,
            pa.win_pct_career_surface,
            pb.win_pct_career_surface,
            pa.name,
        )
        status = self.evaluator.evaluate_confluence(
            pa.model_odds,
            pb.model_odds,
            pa.book_odds,
            pb.book_odds,
            pa.elo,
            pb.elo,
            pa.win_pct_career_surface,
            pb.win_pct_career_surface,
        )
        return status, bet

    def _process_single_row(
        self, row: pd.Series, stats_engine: PointInTimeStats
    ) -> None:
        match_obj, match_date = self._build_point_in_time_match(row, stats_engine)
        pa, pb = match_obj.player_a, match_obj.player_b
        status, bet = self._evaluate_match(match_obj)
        self.records.append({
            "date": match_date.strftime("%Y-%m-%d"),
            "tournament": match_obj.tournament,
            "surface": match_obj.surface,
            "winner": pa.name,
            "loser": pb.name,
            "model_w": pa.model_odds,
            "model_l": pb.model_odds,
            "book_w": pa.book_odds,
            "book_l": pb.book_odds,
            "elo_w": pa.elo,
            "elo_l": pb.elo,
            "surf_w": pa.win_pct_career_surface,
            "surf_l": pb.win_pct_career_surface,
            "strategy_signal": status,
            "bet_placed": bool(bet),
            "bet_won": getattr(bet, "won", None),
            "pnl": getattr(bet, "pnl", 0.0),
        })

    def _export_results(self, filename: str, summary: Dict[str, Any], snapshot: ArchiveSnapshot) -> str:
        filepath = os.path.join(self.output_dir, filename)
        with pd.ExcelWriter(filepath, engine="openpyxl") as writer:
            pd.DataFrame([summary]).to_excel(writer, sheet_name="Summary", index=False)
            pd.DataFrame(snapshot.files).to_excel(writer, sheet_name="Archives", index=False)
            if self.evaluator.bets:
                bets_data = [bet_item.to_dict() for bet_item in self.evaluator.bets]
                pd.DataFrame(bets_data).to_excel(writer, sheet_name="Bets", index=False)
            if self.records:
                pd.DataFrame(self.records).to_excel(writer, sheet_name="AllMatches", index=False)
        return filepath


PointInTimeBacktest = PointInTimeBacktester
