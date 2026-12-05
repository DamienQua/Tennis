"""Cas réels du pipeline : tournoi rattaché à sa source, favori et statistiques."""
from importlib import import_module
from unittest.mock import AsyncMock, MagicMock

from bs4 import BeautifulSoup
import pytest
import requests

from analysis.match_statistics_processor import MatchStatisticsProcessor
from core.tournament_extractor import who_is_favorite
from data_providers.elo_finder import elo_table
from main import fetch_match_previews
from strategy.alpha_strategy import evaluate_alpha_strategy

pipeline = import_module("core.analyze_match")


@pytest.mark.asyncio
@pytest.mark.parametrize(("slug", "title"), [
    ("2026-champaign-ch", "Champaign Ch (USA) - Indoor Hard"),
    ("2026-w75-trnava-itf", "W75 Trnava ITF (SVK) - Indoor Hard"),
])
async def test_tournament_uses_its_own_link(monkeypatch, slug, title):
    profile = f"https://tennisinsight.com/tournament/17/{slug}"
    url = f"https://tennisinsight.com/match/1701/{slug}/r32/a-vs-b"
    previews = f'<div class="panel"><div class="heading-link"><a href="{profile}">{title}</a></div>' \
               f'<div class="match-row-link"><a href="{url}">Match</a></div></div>'
    monkeypatch.setattr("main.fetch_with_retry", AsyncMock(return_value=previews))
    catalog, urls = await fetch_match_previews(None)
    assert urls == [url]
    main = BeautifulSoup(f'<div class="breadcrumbs"><a href="{profile}">Tournament</a></div>', "lxml")
    expected = (title.split(" (")[0], "Indoor Hard")
    fetch = AsyncMock(return_value=f'<div class="breadcrumbs"><span class="current">{title}</span></div>')
    monkeypatch.setattr(pipeline, "fetch_data", fetch)
    assert await pipeline._tournament_metadata(None, url, catalog, main) == expected
    fetch.assert_not_awaited()
    assert await pipeline._tournament_metadata(None, url, ["Colina WTA Ch (CHI) - Clay"], main) == expected
    fetch.assert_awaited_once_with(None, profile)
    fetch.return_value = "<html>Unavailable</html>"
    assert await pipeline._tournament_metadata(None, url, {}, main) is None


@pytest.mark.asyncio
async def test_market_favorite_is_available_before_player_activity(monkeypatch):
    url = "https://tennisinsight.com/match/123/2026-turin-atp-wtf/f/a-vs-b"
    main = BeautifulSoup('<div class="match-time">2099-01-01 12:00 UTC</div>'
                         '<div class="profile-title">Player A</div><div class="profile-title">Player B</div>', "lxml")
    overview = BeautifulSoup('<ul class="mp_bio_left"><li>-1.5</li></ul>'
                             '<ul class="mp_bio_right"><li>+1.5</li></ul>', "lxml")
    assert who_is_favorite(overview) == [1, 0]
    parsed = dict(match_id="123", soup_main=main, soup_overview=overview, ids=("1", "2"))
    monkeypatch.setattr(pipeline, "_fetch_match_soups", AsyncMock(return_value=parsed))
    odds = '{"home-name":"Player A","away-name":"Player B","isFinished":false,"odds":[{"maxOdds":2.7},{"maxOdds":1.5}]}'
    fetch = AsyncMock(return_value=(odds, ""))
    monkeypatch.setattr(import_module("data_providers.odds_match"), "fetch_both_odds", fetch)
    activity = AsyncMock()
    monkeypatch.setattr(pipeline, "last_matchs", activity)
    for function in ("indice_confiance", "h2h_table"):
        monkeypatch.setattr(pipeline, function, AsyncMock())
    monkeypatch.setattr(pipeline, "generate_match_xlsx", lambda match: None)
    match = await pipeline.analyze_match(MagicMock(), {}, url, {url: "Turin ATP WTF (ITA) - Indoor Hard"}, "")
    assert match.player_b.book_odds == 1.5
    assert [call.args[-1] for call in activity.await_args_list] == [[0, 1], [0, 1]]
    fetch.assert_awaited_once()


@pytest.mark.asyncio
async def test_prior_qualifying_match_does_not_clear_current_service_stats():
    soup = BeautifulSoup("""
      <tr><td class="activity-clickthroughs no-link">
        <a href="/match/123/test-open/sf/a-vs-b">Test Open</a></td></tr>
      <tr><td class="activity-clickthroughs no-link">
        <a href="/match/124/another-open/q/a-vs-c">Qualifying</a></td></tr>
    """, "lxml")
    processor = MatchStatisticsProcessor(None, None)
    processor.get_match_statistics = AsyncMock(return_value=(95, 60, 72, 81))
    assert await processor.process_match_statistics("1", "2", "Test Open", soup) == (95, 60, 72, 81)


@pytest.mark.asyncio
async def test_elo_retries_and_preserves_cache_on_bad_content(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("data_providers.elo_finder.asyncio.sleep", AsyncMock())
    def response(status, content):
        result = requests.Response()
        result.status_code = status
        result._content = content.encode()
        result.raw = MagicMock()
        return result
    header = "<tr><th>Elo Rank</th><th>Player</th><th>hElo</th><th>cElo</th><th>gElo</th></tr>"
    row = "<tr><td>1</td><td>Player A</td><td>1950</td><td>1900</td><td>1800</td></tr>"
    table = "<table>" + header + row + "</table>"
    get = MagicMock(side_effect=[response(503, ""), response(200, table), response(200, "No table")])
    monkeypatch.setattr(requests, "get", get)
    assert await elo_table("ATP") == "Player A 1950 1900 1800\n"
    with pytest.raises(ValueError):
        await elo_table("ATP", ttl_seconds=-1)
    assert (tmp_path / "ATP_ELO.txt").read_text().strip() == "Player A 1950 1900 1800"
    assert get.call_count == 3
    assert get.call_args.args == ("https://www.tennisabstract.com/reports/atp_elo_ratings.html",)


def test_book_price_one_point_zero_one_is_present_but_out_of_range():
    result = evaluate_alpha_strategy(1.25, 4.50, 1.01, 4.20, 2100, 1800)
    assert not result["bet_recommended"]
    assert result["ev_j1_str"] != "-"
    assert result["signal_j1"] != "Données incomplètes"
