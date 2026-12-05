"""Verify that only a result for the bet's match and both participants can settle it."""

from contextlib import closing
import sqlite3
from unittest.mock import AsyncMock, MagicMock

import pytest

from core.database import TennisDatabase
from core.models import MatchAnalysisData, PlayerStats
from strategy import result_settler

MATCH_ID = "260684301"
URL = f"https://tennisinsight.com/match/{MATCH_ID}/2026-turin-atp-wtf/f/zverev-vs-alcaraz"
PLAYERS = ("Alexander Zverev", "Carlos Alcaraz")
BET = {"match_url": URL, "player_a": PLAYERS[0], "player_b": PLAYERS[1], "selected_player": PLAYERS[1]}


def response(markup):
    context = MagicMock()
    context.__aenter__.return_value.status = 200
    context.__aenter__.return_value.text = AsyncMock(return_value=markup)
    return context


def stats_panel(match_id=MATCH_ID, heading="Carlos Alcaraz d. Alexander Zverev", score="6-2 7-6(7)"):
    return (
        f'<div id="modal-match-stats-{match_id}"><div class="modal-content match-stats">'
        '<div class="modal-body"><div class="row"><div class="col-xs-12 text-center">'
        f'<h3>{heading}</h3><h3>Turin: Final</h3><h4>{score}</h4>'
        '</div></div></div></div></div>'
    )


@pytest.mark.asyncio
async def test_official_stats_settle_finished_match_once(tmp_path):
    db = TennisDatabase(str(tmp_path / "test.db"))
    match = MatchAnalysisData(match_url=URL, player_a=PlayerStats(name=PLAYERS[0]),
                              player_b=PlayerStats(name=PLAYERS[1]))
    db.save_bet(match, {
        "bet_recommended": True, "selected_player": PLAYERS[1], "book_odds": 2.0,
        "model_odds": 1.5, "model_prob": 0.6, "ev_percent": 20.0, "elo_diff": 200,
        "kelly_stake_pct": 2,
    })
    session = MagicMock()
    session.get.return_value = response('<div class="match-score">6-2 7-6(7)</div>')
    session.post.return_value = response(stats_panel())
    assert await result_settler._check_single_bet(session, db, BET)
    session.post.assert_called_once_with(result_settler._STATS_URL,
                                         data={"action": "showMatchStats", "matchID": MATCH_ID})
    assert not await result_settler._check_single_bet(session, db, BET)
    with closing(sqlite3.connect(db.db_path)) as conn:
        assert conn.execute("SELECT status, winner, profit_units FROM bets").fetchone() == (
            "Gagné", "Carlos Alcaraz", 2.0,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("panel", [
    stats_panel(match_id="999"),
    stats_panel(heading="Carlos Alcaraz d. Taylor Fritz"),
    stats_panel(heading="Taylor Fritz d. Alexander Zverev"),
    '<div class="comment">Carlos Alcaraz def. Alexander Zverev</div>',
])
async def test_invalid_stats_panel_leaves_finished_bet_pending(panel, monkeypatch):
    session, db = MagicMock(), MagicMock()
    session.get.return_value = response('<div class="match-score">6-2 7-6(7)</div>')
    session.post.return_value = response(panel)
    clv = AsyncMock()
    monkeypatch.setattr(result_settler, "_refresh_clv_for_pending", clv)
    assert not await result_settler._check_single_bet(session, db, BET)
    db.settle_bet.assert_not_called()
    clv.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("status_html", "should_refresh"), [
    ('<div class="match-time">On court at 2099-12-01 15:00 GMT</div>', True),
    ('<div class="match-time">In Progress</div><div class="match-score">3-2</div>', False),
    ('<div class="player">No status</div>', False),
])
async def test_old_result_in_comment_cannot_settle_bet(status_html, should_refresh, monkeypatch):
    session, db = MagicMock(), MagicMock()
    session.get.return_value = response(status_html + '<div class="user-comment">Earlier: '
        '<div class="result-banner">Alexander Zverev def. Carlos Alcaraz 6-4 6-4</div></div>')
    clv = AsyncMock()
    monkeypatch.setattr(result_settler, "_refresh_clv_for_pending", clv)
    assert not await result_settler._check_single_bet(session, db, BET)
    db.settle_bet.assert_not_called()
    session.post.assert_not_called()
    assert clv.await_count == int(should_refresh)


@pytest.mark.asyncio
@pytest.mark.parametrize(("score", "void"), [("w/o", True), ("3-2 ret.", True), ("6-4 1-0 ret.", False)])
async def test_stats_panel_respects_void_rules(score, void):
    session = MagicMock()
    session.post.return_value = response(stats_panel(score=score))
    assert await result_settler._stats_result(session, MATCH_ID, PLAYERS, "") == (PLAYERS[1], void)
