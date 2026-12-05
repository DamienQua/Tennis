"""Tests unitaires pour la base SQLite TennisDatabase, CLV, dump SQL et ROI."""

from datetime import datetime
import os
import sqlite3
import pytest
from core.database import TennisDatabase
from core.match_filter import MatchFilter
from core.models import MatchAnalysisData, PlayerStats


def _sample_match(url_suffix: str = "500") -> MatchAnalysisData:
    return MatchAnalysisData(
        match_url=f"https://tennisinsight.com/match/{url_suffix}/{datetime.now().year}-atp-lyon/sf/fils-vs-humbert",
        tournament="Lyon ATP 250",
        surface="Clay",
        player_a=PlayerStats(name="Arthur Fils", model_odds=1.55, book_odds=1.85, elo=1941.2,
                             data_sources={"activity"}),
        player_b=PlayerStats(name="Ugo Humbert", model_odds=2.35, book_odds=2.00, elo=1700.8,
                             data_sources={"activity"}),
    )


def test_database_match_deduplication_and_sql_dump(tmp_path):
    """Vérifie l'insertion unique, l'export en dump SQL texte et la restauration."""
    db_path = str(tmp_path / "test_matches.db")
    dump_path = str(tmp_path / "tennis_ai_dump.sql")
    daily_txt = str(tmp_path / "Matchs.txt")

    db = TennisDatabase(db_path=db_path, dump_path=dump_path)
    match = _sample_match()

    assert db.save_match(match, daily_file=daily_txt) is True
    assert db.save_match(match, daily_file=daily_txt) is False
    assert db.export_sql_dump() == dump_path

    # Suppression du .db binaire et reconstruction automatique depuis le dump SQL
    os.remove(db_path)
    db_restored = TennisDatabase(db_path=db_path, dump_path=dump_path)
    assert db_restored.is_match_analyzed(match.match_url) is True


@pytest.mark.parametrize(("field", "missing"), [
    ("book_odds", 1.0), ("elo", 0.0), ("data_sources", set()),
])
def test_incomplete_match_retried_until_complete(tmp_path, field, missing):
    db_path = str(tmp_path / "retry.db")
    daily = str(tmp_path / "daily.txt")
    db = TennisDatabase(db_path)
    partial = _sample_match()
    setattr(partial.player_a, field, missing)
    assert db.save_match(partial, daily)
    assert not db.is_match_analyzed(partial.match_url)

    # Un autre passage retrouve le même match sous un slug différent.
    db = TennisDatabase(db_path)
    complete = _sample_match()
    complete.match_url += "-updated/"
    assert MatchFilter.should_process(complete.match_url, db.load_reviewed_urls())
    assert db.save_match(complete, daily)
    assert db.is_match_analyzed(complete.match_url)
    assert not MatchFilter.should_process(complete.match_url, db.load_reviewed_urls())
    assert not db.save_match(partial, daily)  # une réponse tardive ne le dégrade pas
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT book_odds_a, elo_a, form_stats_valid FROM matches").fetchall() == [
            (complete.player_a.book_odds, complete.player_a.elo, 1)
        ]


def test_legacy_dump_keeps_complete_matches_and_retries_missing_odds(tmp_path):
    dump = tmp_path / "legacy.sql"
    dump.write_text("""
        CREATE TABLE matches (
            match_url TEXT PRIMARY KEY, analyzed_at TEXT NOT NULL, tournament TEXT, surface TEXT,
            player_a TEXT, player_b TEXT, model_odds_a REAL, model_odds_b REAL, book_odds_a REAL,
            book_odds_b REAL, elo_a REAL, elo_b REAL, confidence_index REAL, summary_line TEXT
        );
        INSERT INTO matches VALUES ('/match/501/', 'old', 'Lyon', 'Clay', 'A', 'B',
                                    1.55, 2.35, 1.85, 2.0, 1941, 1701, 1, 'complete');
        INSERT INTO matches VALUES ('/match/502/', 'old', 'Lyon', 'Clay', 'A', 'B',
                                    1.55, 2.35, NULL, 2.0, 1941, 1701, 1, 'partial');
    """, encoding="utf-8")
    db = TennisDatabase(str(tmp_path / "restored.db"), str(dump))
    assert db.load_reviewed_urls() == {"/match/501"}
    assert db.save_match(_sample_match("502"), str(tmp_path / "daily.txt"))
    assert db.load_reviewed_urls() == {"/match/501", "/match/502"}


def test_database_clv_void_and_roi(tmp_path):
    """Vérifie le calcul CLV, le remboursement sur forfait (w/o) et le bilan ROI."""
    db = TennisDatabase(db_path=str(tmp_path / "test_bets.db"))
    xlsx_path = str(tmp_path / "Paris_Alpha_5_Plus.xlsx")
    match_won = _sample_match("501")
    match_void = _sample_match("502")

    alpha_res = {
        "bet_recommended": True,
        "selected_player": "Arthur Fils",
        "book_odds": 1.85,
        "model_odds": 1.55,
        "model_prob": 0.58,
        "ev_percent": 7.3,
        "elo_diff": 240.4,
        "kelly_stake_pct": 2.0,
    }
    assert db.save_bet(match_won, alpha_res) is True
    assert db.save_bet(match_void, alpha_res) is True

    db.update_closing_odds(match_won.match_url, 1.70)
    db.settle_bet(match_won.match_url, "Arthur Fils", is_void=False)
    db.settle_bet(match_void.match_url, "Ugo Humbert", is_void=True)

    roi = db.get_roi_summary()
    assert roi == {
        "settled": 1,
        "won": 1,
        "winrate": 100.0,
        "profit": 1.70,
        "roi": 85.0,
        "avg_clv": 8.82,
    }
    assert db.export_bets_to_excel(filepath=xlsx_path) == xlsx_path
