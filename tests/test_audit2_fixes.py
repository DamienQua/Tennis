"""Tests de non-régression couvrant les 8 anomalies de la seconde passe d'audit."""

from datetime import datetime, timezone
import importlib
import json
import sqlite3
from unittest.mock import AsyncMock, MagicMock, patch
import aiohttp
from bs4 import BeautifulSoup
import pandas as pd
import pytest

from analysis.compare_players import compare_players
from analysis.last_matchs import TennisMatchAnalyzer
from backtest.historical_odds import HistoricalOddsProvider
from backtest.point_in_time_stats import INITIAL_ELO, PointInTimeStats
from backtest.run_backtest import _apply_historical_elo_and_recompute
from core.database import TennisDatabase
from core.models import MatchAnalysisData, PlayerStats
from core.tournament_extractor import check_match_prematch_status
from main import fetch_match_previews, main
from strategy.alpha_strategy import evaluate_alpha_strategy
from strategy.result_settler import _parse_match_outcome

odds_mod = importlib.import_module("data_providers.odds_match")
cp_mod = importlib.import_module("analysis.compare_players")


class _FakeHttpContext:
    def __init__(self, status: int = 200, body: str = ""):
        self.status = status
        self._body = body

    def raise_for_status(self):
        if self.status >= 400:
            raise aiohttp.ClientResponseError(
                request_info=MagicMock(),
                history=(),
                status=self.status,
                message=f"HTTP {self.status}",
            )

    async def text(self):
        return self._body

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


@pytest.mark.asyncio
async def test_audit2_p2_http_403_not_masked_by_soft_fail_on_outage():
    """Une erreur HTTP permanente (401/403/404) sur match-previews n'est pas masquée en outage."""
    session = MagicMock()
    session.get.return_value = _FakeHttpContext(status=403, body="Forbidden")

    with pytest.raises(aiohttp.ClientResponseError) as exc_info:
        await fetch_match_previews(session)
    assert exc_info.value.status == 403
    assert session.get.call_count == 1

    fake_db = MagicMock()
    fake_db.get_pending_bets.return_value = []
    err_403 = aiohttp.ClientResponseError(
        request_info=MagicMock(), history=(), status=403, message="Forbidden"
    )
    with (
        patch("main.TennisDatabase", return_value=fake_db),
        patch("main.login", new=AsyncMock()),
        patch("main.elo_table", new=AsyncMock(return_value="")),
        patch("main.fetch_match_previews", new=AsyncMock(side_effect=err_403)),
    ):
        with pytest.raises(aiohttp.ClientResponseError):
            await main(["--with-update-results", "--soft-fail-on-outage"])


@pytest.mark.asyncio
async def test_audit2_p1_na_percentages_not_treated_as_valid_stats():
    """Des tableaux HTML contenant uniquement 'N/A' ne valident pas has_sufficient_stats."""
    na_html = BeautifulSoup(
        '<table class="stats-table"><tr><td>N/A</td><td>N/A</td><td>N/A</td><td>N/A</td></tr></table>',
        "lxml",
    )
    valid_zero_html = BeautifulSoup(
        '<table class="stats-table"><tr><td>0%</td><td>0%</td><td>0%</td><td>0%</td></tr></table>',
        "lxml",
    )

    match_na = MatchAnalysisData(
        match_url="https://tennisinsight.com/match/1/2026-atp/r16/a-vs-b",
        surface="Hard",
        player_a=PlayerStats(name="Player A", elo=2100.0, book_odds=1.80),
        player_b=PlayerStats(name="Player B", elo=1800.0, book_odds=2.10),
    )

    analyzer = TennisMatchAnalyzer(MagicMock(), "https://example.test")
    analyzer._fetch_match_context = AsyncMock(return_value=("ATP", na_html, na_html))
    analyzer.match_statistics_processor.process_match_statistics = AsyncMock(
        return_value=(0, 0.0, 0.0, 0.0)
    )
    analyzer._update_player_odds = AsyncMock()

    await analyzer.analyze_match(0.0, match_na, "1", "10", last_flag=0)
    await analyzer.analyze_match(0.0, match_na, "2", "10", last_flag=1)

    assert match_na.has_sufficient_stats() is False
    compare_players(match_na)
    res = evaluate_alpha_strategy(match_na)
    assert res["bet_recommended"] is False
    assert res["signal_j1"] == "Données incomplètes"

    # Un vrai '0%' numérique reste accepté comme source valide
    match_zero = MatchAnalysisData(
        match_url="https://tennisinsight.com/match/2/2026-atp/r16/a-vs-b",
        surface="Hard",
        player_a=PlayerStats(name="Player A"),
        player_b=PlayerStats(name="Player B"),
    )
    analyzer._fetch_match_context = AsyncMock(
        return_value=("ATP", valid_zero_html, valid_zero_html)
    )
    await analyzer.analyze_match(0.0, match_zero, "1", "11", last_flag=0)
    await analyzer.analyze_match(0.0, match_zero, "2", "11", last_flag=1)
    assert match_zero.has_sufficient_stats() is True


def test_audit2_p1_single_historical_candidate_respects_date_tournament_round(tmp_path):
    """Un candidat unique en archive (AO janvier) est refusé si on demande Turin novembre / Finale."""
    df = pd.DataFrame([
        {
            "Date": "2026-01-30",
            "Tournament": "Australian Open",
            "Round": "Semifinals",
            "Winner": "Alcaraz C.",
            "Loser": "Zverev A.",
            "B365W": 1.14,
            "B365L": 5.50,
            "PSW": 1.15,
            "PSL": 5.60,
        }
    ])
    df.to_excel(tmp_path / "atp_2026.xlsx", index=False)
    provider = HistoricalOddsProvider(data_dir=str(tmp_path))

    assert (
        provider.get_match_odds(
            "Alexander Zverev",
            "Carlos Alcaraz",
            2026,
            "atp",
            tournament="Turin ATP WTF",
            match_date="2026-11-22",
            round_name="Final",
        )
        is None
    )
    assert (
        provider.get_match_odds(
            "Alexander Zverev", "Carlos Alcaraz", 2026, "atp", tournament="Turin ATP WTF"
        )
        is None
    )
    assert (
        provider.get_match_odds(
            "Alexander Zverev", "Carlos Alcaraz", 2026, "atp", round_name="Final"
        )
        is None
    )
    # Le bon contexte retourne bien le match
    ao = provider.get_match_odds(
        "Alexander Zverev",
        "Carlos Alcaraz",
        2026,
        "atp",
        tournament="Australian Open",
        match_date="2026-01-30",
        round_name="SF",
    )
    assert ao is not None
    assert ao["tournament"] == "Australian Open"


def test_audit2_p1_point_in_time_resolves_full_names_and_run_backtest_recomputes(
    tmp_path, monkeypatch
):
    """PointInTimeStats résout 'Alexander Zverev' -> 'Zverev A.' et run_backtest recalcule les cotes."""
    df = pd.DataFrame([
        {"Date": "2026-01-10", "Surface": "Hard", "Winner": "Alcaraz C.", "Loser": "Zverev A."},
        {"Date": "2026-02-10", "Surface": "Hard", "Winner": "Alcaraz C.", "Loser": "Fritz T."},
        {"Date": "2026-03-10", "Surface": "Hard", "Winner": "Alcaraz C.", "Loser": "Sinner J."},
        {"Date": "2026-05-10", "Surface": "Hard", "Winner": "Zverev A.", "Loser": "Fritz T."},
        {"Date": "2026-06-10", "Surface": "Hard", "Winner": "Zverev A.", "Loser": "Sinner J."},
    ])
    stats = PointInTimeStats(df)
    cutoff = pd.Timestamp("2026-11-22")

    elo_z_full = stats.get_player_elo_before("Alexander Zverev", cutoff, "Hard")
    elo_z_abbr = stats.get_player_elo_before("Zverev A.", cutoff, "Hard")
    elo_a_full = stats.get_player_elo_before("Carlos Alcaraz", cutoff, "Hard")
    elo_a_abbr = stats.get_player_elo_before("Alcaraz C.", cutoff, "Hard")

    assert elo_z_full == elo_z_abbr != INITIAL_ELO
    assert elo_a_full == elo_a_abbr > elo_z_full

    # Vérifie que _apply_historical_elo_and_recompute met à jour ELO et model_odds sans fuite future
    future_weights = tmp_path / "future.json"
    future_weights.write_text(
        json.dumps({
            "hard": {
                "rank": 15.0,
                "form": 5.0,
                "surface": 5.0,
                "elo": 0.45,
                "trj": 0.90,
                "accepted": True,
                "trained_until": "2026-12-31",
                "brier_before": 0.24,
                "brier_after": 0.20,
            }
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(cp_mod, "CALIBRATED_WEIGHTS_PATH", str(future_weights))

    match = MatchAnalysisData(
        match_url="https://tennisinsight.com/match/260684301/2026-turin/f/zverev-vs-alcaraz",
        surface="Hard",
        player_a=PlayerStats(name="Alexander Zverev", ranking=3, win_pct_career=75.0),
        player_b=PlayerStats(name="Carlos Alcaraz", ranking=3, win_pct_career=75.0),
    )
    compare_players(match, as_of_date="2026-11-22")
    odds_before_elo = match.player_b.model_odds

    _apply_historical_elo_and_recompute(match, stats, cutoff)
    assert match.player_a.elo == elo_z_abbr
    assert match.player_b.elo == elo_a_abbr
    assert match.player_b.model_odds < odds_before_elo


def test_audit2_p1_database_settle_bet_distinguishes_pliskova_sisters(tmp_path):
    """Un pari sur Karolina Pliskova doit être réglé Perdu si Kristyna Pliskova gagne."""
    db = TennisDatabase(db_path=str(tmp_path / "pliskova.db"))
    url = "https://tennisinsight.com/match/888/2026-wta/r16/karolina-pliskova-vs-kristyna-pliskova"
    match = MatchAnalysisData(
        match_url=url,
        tournament="Prague WTA 250",
        surface="Hard",
        player_a=PlayerStats(name="Karolina Pliskova", model_odds=1.50, book_odds=2.00, elo=1950.0),
        player_b=PlayerStats(name="Kristyna Pliskova", model_odds=2.40, book_odds=1.90, elo=1780.0),
    )
    db.save_bet(
        match,
        {
            "bet_recommended": True,
            "selected_player": "Karolina Pliskova",
            "book_odds": 2.00,
            "model_odds": 1.50,
            "model_prob": 0.62,
            "ev_percent": 24.0,
            "elo_diff": 170.0,
            "kelly_stake_pct": 2.0,
        },
    )

    # Un vainqueur abrégé ambigu 'K. Pliskova' ne doit PAS régler le pari
    db.settle_bet(url, "K. Pliskova")
    assert len(db.get_pending_bets()) == 1

    # Le nom complet 'Kristyna Pliskova' règle bien le pari sur Karolina en Perdu (-2.0u)
    db.settle_bet(url, "Kristyna Pliskova")
    roi = db.get_roi_summary()
    assert roi["settled"] == 1
    assert roi["won"] == 0
    assert roi["profit"] == -2.0


@pytest.mark.parametrize(
    "payload",
    [
        '{"home-name": "Alexander Zverev", "away-name": "Carlos Alcaraz", "isFinished": true, "maxOdds": 2.70, "maxOdds": 1.50}',
        '{"isFinished": true, "home-name": "Alexander Zverev", "away-name": "Carlos Alcaraz", "maxOdds": 2.70, "maxOdds": 1.50}',
        r'{\"isFinished\": true, \"home-name\": \"Alexander Zverev\", \"away-name\": \"Carlos Alcaraz\", \"maxOdds\": 2.70, \"maxOdds\": 1.50}',
        r'{\"home-name\": \"Alexander Zverev\", \"away-name\": \"Carlos Alcaraz\", \"isLive\": true, \"maxOdds\": 2.70, \"maxOdds\": 1.50}',
        '&quot;isFinished&quot;: true, &quot;home-name&quot;: &quot;Alexander Zverev&quot;, &quot;away-name&quot;: &quot;Carlos Alcaraz&quot;, &quot;maxOdds&quot;: 2.70, &quot;maxOdds&quot;: 1.50',
    ],
)
def test_audit2_p2_odds_match_rejects_spaced_escaped_and_reordered_finished_or_live(payload):
    """Les statuts isFinished/isLive avec espaces, échappés ou placés avant home-name sont rejetés."""
    match = MatchAnalysisData(
        match_url="https://tennisinsight.com/match/260684301/2026-turin/f/zverev-vs-alcaraz",
        player_a=PlayerStats(name="Alexander Zverev"),
        player_b=PlayerStats(name="Carlos Alcaraz"),
    )
    assert odds_mod.process_odds(payload, match) is False
    assert match.player_a.book_odds == 0.0
    assert match.player_b.book_odds == 0.0


def test_audit2_p1_real_tennisinsight_match_time_score_and_unknown_status():
    """Le vrai DOM TennisInsight (h1 joueur + .match-time + .match-score) bloque un match fini."""
    real_like_finished = BeautifulSoup(
        """
        <html><body>
          <div class="sidebar"><a href="/match/999">YOU d SPE 6-3 6-2</a></div>
          <div class="player-box"><h1>(2) Carlos Alcaraz Spain</h1></div>
          <div class="match-meta">
            <div class="match-time">On court at 2026-11-22 17:13 GMT</div>
            <div class="match-score">6-2 7-6(7)</div>
          </div>
        </body></html>
        """,
        "lxml",
    )
    ok, reason = check_match_prematch_status(
        real_like_finished, None, now_utc=datetime(2026, 11, 22, 16, 0, tzinfo=timezone.utc)
    )
    assert ok is False
    assert reason == "match_finished"

    real_like_prematch = BeautifulSoup(
        """
        <html><body>
          <div class="player-box"><h1>(2) Carlos Alcaraz Spain</h1></div>
          <div class="match-time">On court at 2026-11-22 17:13 GMT</div>
        </body></html>
        """,
        "lxml",
    )
    ok_pre, reason_pre = check_match_prematch_status(
        real_like_prematch, None, now_utc=datetime(2026, 11, 22, 16, 0, tzinfo=timezone.utc)
    )
    assert (ok_pre, reason_pre) == (True, "prematch")

    ok_late, reason_late = check_match_prematch_status(
        real_like_prematch, None, now_utc=datetime(2026, 11, 22, 18, 0, tzinfo=timezone.utc)
    )
    assert ok_late is False
    assert "match_started" in reason_late

    # Page sans horaire ni score -> statut inconnu refusé
    unknown_soup = BeautifulSoup("<html><body><h1>(2) Carlos Alcaraz Spain</h1></body></html>", "lxml")
    assert check_match_prematch_status(unknown_soup, None) == (False, "status_unknown")

    # Règlement sur résultat adjacent à l'en-tête joueur (hors match-preview-header) + ignore sidebar
    adjacent_result_html = """
    <html><body>
      <div class="sidebar"><a href="/match/1">Alexander Zverev def. Carlos Alcaraz 6-0 6-0</a></div>
      <div class="player-box"><h1>(2) Carlos Alcaraz Spain</h1></div>
      <div class="result-banner">Carlos Alcaraz def. Alexander Zverev 6-2 7-6(7)</div>
    </body></html>
    """
    winner, is_void = _parse_match_outcome(
        adjacent_result_html, player_a="Alexander Zverev", player_b="Carlos Alcaraz"
    )
    assert winner == "Carlos Alcaraz"
    assert is_void is False


def test_audit2_p2_legacy_import_deduplicates_existing_trailing_slash(tmp_path):
    """L'import legacy ne recrée pas de doublon si la ligne existe déjà avec barre finale."""
    db_file = tmp_path / "legacy_dup.db"
    TennisDatabase(db_path=str(db_file))
    url_slash = "https://tennisinsight.com/match/260684301/2026-turin/f/zverev-vs-alcaraz/"

    with sqlite3.connect(db_file) as conn:
        conn.execute(
            """
            INSERT INTO matches (
                match_url, analyzed_at, tournament, surface, player_a, player_b,
                model_odds_a, model_odds_b, book_odds_a, book_odds_b,
                elo_a, elo_b, confidence_index, summary_line
            ) VALUES (?, '2026-11-22T10:00:00', 'Turin', 'Hard', 'Zverev', 'Alcaraz',
                      2.0, 1.8, 2.1, 1.7, 2000, 2100, 1.0, 'summary')
            """,
            (url_slash,),
        )
        conn.commit()

    legacy_txt = tmp_path / "Reviewed_Matchs.txt"
    legacy_txt.write_text(
        f"Turin, Hard, Zverev, Alcaraz, 2.0, 1.8, 2.1, 1.7, 2000, 2100, 80, 85, 1.0, 75, 80, {url_slash}\n",
        encoding="utf-8",
    )

    with sqlite3.connect(db_file) as conn:
        TennisDatabase._import_legacy_reviewed(conn, filepath=str(legacy_txt))
        count = conn.execute("SELECT COUNT(*) FROM matches").fetchone()[0]
    assert count == 1
