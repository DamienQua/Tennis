"""Construction commune des entrées modèle strictement avant la date du match."""

from typing import Optional

import pandas as pd

from analysis.compare_players import compare_players
from backtest.point_in_time_stats import PointInTimeStats
from core.models import ConfidenceMetrics, MatchAnalysisData, PlayerStats
from utils.helpers import safe_float, safe_int


def _historical_profile(player, stats, cutoff, surface):
    dates = stats.player_dates.get(stats.resolve_player_key(player.name), [])
    if not dates or dates[0] >= cutoff:
        # Pas de match antérieur : les 50 % de repli ne sont pas des données observées.
        return PlayerStats(name=player.name, ranking=player.ranking, book_odds=player.book_odds,
                           elo=stats.get_player_elo_before(player.name, cutoff, surface))
    profile = stats.get_player_profile_before(player.name, cutoff, surface)
    return PlayerStats(
        name=player.name, ranking=player.ranking, book_odds=player.book_odds,
        elo=stats.get_player_elo_before(player.name, cutoff, surface),
        win_pct_last_10=profile["win_pct_last_10"],
        win_pct_last_50=profile["win_pct_last_50"],
        win_pct_1y=profile["win_pct_1y"],
        win_pct_career=profile["win_pct_career"],
        win_pct_1y_surface=profile["win_pct_1y_surface"],
        win_pct_career_surface=profile["win_pct_career_surface"],
        matches_last_month=int(profile["matches_last_month"]),
        data_sources={"point_in_time"},
    )


def rebuild_historical_match(
    match: MatchAnalysisData, stats: PointInTimeStats, cutoff: pd.Timestamp,
    weights_override: Optional[dict] = None,
) -> MatchAnalysisData:
    """Les seuls champs d'entrée conservés sont l'identité, le rang et les cotes pré-match."""
    cutoff = pd.Timestamp(cutoff).normalize()
    a, b = match.player_a, match.player_b
    match.player_a = _historical_profile(a, stats, cutoff, match.surface)
    match.player_b = _historical_profile(b, stats, cutoff, match.surface)
    match.h2h = stats.get_h2h_before(a.name, b.name, cutoff, match.surface)
    match.confidence = ConfidenceMetrics()
    return compare_players(match, weights_override=weights_override, as_of_date=cutoff.date().isoformat())


def build_archive_match(
    row: pd.Series, stats: PointInTimeStats, *, a_is_winner: bool = True,
    match_url: str = "", markets=("PS", "B365"), weights_override=None,
) -> MatchAnalysisData:
    """Associe correctement rangs/cotes aux joueurs ; seul l'historique fournit les statistiques."""
    winner = PlayerStats(name=str(row["Winner"]), ranking=safe_int(row.get("WRank"), 200) or 200)
    loser = PlayerStats(name=str(row["Loser"]), ranking=safe_int(row.get("LRank"), 200) or 200)
    for market in markets:
        winner_odds, loser_odds = (safe_float(row.get(f"{market}{suffix}")) for suffix in ("W", "L"))
        if winner_odds > 1 and loser_odds > 1:
            winner.book_odds, loser.book_odds = winner_odds, loser_odds
            break
    a, b = (winner, loser) if a_is_winner else (loser, winner)
    match = MatchAnalysisData(match_url=match_url, tournament=str(row["Tournament"]),
                              surface=str(row["Surface"]), player_a=a, player_b=b)
    return rebuild_historical_match(match, stats, pd.Timestamp(row["Date"]), weights_override)
