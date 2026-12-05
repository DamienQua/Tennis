import json

import pandas as pd
import pytest

from backtest.historical_odds import HistoricalOddsProvider
from backtest.point_in_time_stats import PointInTimeStats
from core.database import _winner_matches
from core.models import MatchAnalysisData, PlayerStats
from data_providers.elo_matcher import EloMatcher
from data_providers.odds_match import process_odds
from utils.player_identity import names_match, resolve_name


def test_full_names_take_precedence_over_similar_spelling():
    ratings = "Xiyu Wang 1742.9 1700 1600\nXin Yu Wang 1688.9 1620 1679"
    assert EloMatcher.find_elo_ratings(ratings, "Xinyu Wang", "Xiyu Wang", "Hard") == (
        "1688.9", "1742.9",
    )
    match = MatchAnalysisData("", player_a=PlayerStats(name="Karolina Pliskova"),
                              player_b=PlayerStats(name="Iga Swiatek"))
    wrong_event = {"home-name": "Kristyna Pliskova", "away-name": "Iga Swiatek",
                   "odds": [{"maxOdds": 8.5}, {"maxOdds": 1.05}]}
    assert not process_odds(json.dumps(wrong_event), match)
    assert match.player_a.book_odds == 0


def test_archive_abbreviations_preserve_prefix_and_compound_surname():
    data = pd.DataFrame([
        {"Date": "2026-01-01", "Winner": "Wang Xin.", "Loser": "Wang Xiy.", "Surface": "Hard"},
        {"Date": "2026-01-03", "Winner": "Pliskova Ka.", "Loser": "Swiatek I.", "Surface": "Hard"},
    ])
    index = PointInTimeStats(data)
    assert index.resolve_player_key("Xinyu Wang") == "wang xin."
    assert index.resolve_player_key("Xiyu Wang") == "wang xiy."
    assert index.resolve_player_key("Kristyna Pliskova") == ""
    assert _winner_matches("Alex De Minaur", "De Minaur A.")
    assert _winner_matches("Roberto Bautista Agut", "Bautista Agut R.")
    assert _winner_matches("Xinyu Wang", "Wang Xin.")
    assert names_match("Juan Manuel Cerundolo", "Cerundolo J.M.")
    assert resolve_name("K. Pliskova", ["Kristyna Pliskova", "Karolina Pliskova"]) is None


@pytest.mark.parametrize("flag,value", [
    ("isLive", "true"), ("isFinished", "true"), ("live", True),
    ("status", "cancelled"), ("event-stage-name", "postponed"),
])
def test_name_only_event_uses_full_status_policy(flag, value):
    match = MatchAnalysisData("", player_a=PlayerStats(name="Carlos Alcaraz"),
                              player_b=PlayerStats(name="Alexander Zverev"))
    odds = {"name": "Carlos Alcaraz - Alexander Zverev",
            "market": [{"maxOdds": 1.5}, {"maxOdds": 2.7}]}
    assert not process_odds(json.dumps({**odds, flag: value}), match)
    assert process_odds(json.dumps({**odds, "isLive": False}), match)


def test_archive_requires_matching_edition_and_uses_actual_draw(tmp_path):
    common = {"Tournament": "Adelaide International 1", "Date": "2026-01-05",
              "Round": "2nd Round", "B365W": 1.5, "B365L": 2.8}
    winners = ["De Minaur A."] + [f"Winner{i} A." for i in range(7)]
    rows = [{**common, "Winner": name, "Loser": f"Loser{i} B."}
            for i, name in enumerate(winners)]
    rows += [{**common, "Winner": winners[i], "Loser": winners[i+1],
              "Date": "2026-01-06", "Round": "Quarterfinals"} for i in range(0, 8, 2)]
    pd.DataFrame(rows).to_excel(tmp_path / "atp_2026.xlsx", index=False)
    provider = HistoricalOddsProvider(str(tmp_path))
    args = ("Alex De Minaur", "Loser0 B.", 2026)
    assert provider.get_match_odds(*args, tournament="Adelaide 2 ATP 250") is None
    assert provider.get_match_odds(*args, tournament="Adelaide 1 ATP 250", round_name="R32") is None
    row, player_a_won = provider.find_match_row(
        *args, tournament="Adelaide 1 ATP 250", match_date="2026-01-05", round_name="R16"
    )
    assert row.Winner == "De Minaur A." and player_a_won
