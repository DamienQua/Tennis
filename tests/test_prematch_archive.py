import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import pandas as pd
import pytest

from backtest.archive_match import build_archive_match, rebuild_historical_match
from backtest.archive_snapshot import ArchiveSnapshot
from backtest.backtest_engine import BacktestEngine
from backtest.historical_odds import HistoricalOddsProvider
from backtest.point_in_time_backtest import PointInTimeBacktester
from backtest.point_in_time_stats import PointInTimeStats
from backtest.run_backtest import _analyze_single_match
from core.models import H2HMetrics, MatchAnalysisData, PlayerStats


def _archive():
    rows = [
        ("2023-01-03", "Alcaraz C.", "Zverev A.", "Pune"),
        ("2023-01-04", "Zverev A.", "Alcaraz C.", "Pune"),
        ("2023-01-05", "Alcaraz C.", "Zverev A.", "Adelaide"),
        ("2023-01-07", "Alcaraz C.", "Zverev A.", "Future"),
    ]
    frame = pd.DataFrame(rows, columns=["Date", "Winner", "Loser", "Tournament"])
    return frame.assign(Surface="Hard", Round="The Final", Comment="Completed",
                        WRank=3, LRank=5, B365W=1.5, B365L=2.7)


def test_snapshot_is_replayable_after_source_changes(tmp_path):
    source = tmp_path / "atp_2023.xlsx"
    initial = _archive()
    initial.to_excel(source, index=False)
    first = ArchiveSnapshot.capture(tmp_path, tmp_path / "out", ("atp",), 2023)
    initial.iloc[:-1].to_excel(source, index=False)
    second = ArchiveSnapshot.capture(tmp_path, tmp_path / "out", ("atp",), 2023)
    assert first.directory != second.directory
    assert len(first.load("atp")) == 4
    assert len(second.load("atp")) == 3


def test_backtest_season_includes_december_opener_without_replaying_previous_season(tmp_path):
    prior = _archive().iloc[:1].assign(Date="2022-12-01")
    current = _archive().iloc[:2].assign(Date=["2022-12-31", "2023-01-03"])
    prior.to_excel(tmp_path / "atp_2022.xlsx", index=False)
    current.to_excel(tmp_path / "atp_2023.xlsx", index=False)
    tester = PointInTimeBacktester(data_dir=str(tmp_path), output_dir=str(tmp_path / "out"))
    tester.run_backtest_for_year(2023, "atp")
    assert [record["date"] for record in tester.records] == ["2022-12-31", "2023-01-03"]
    assert tester.records[0]["elo_w"] > 1500  # l'historique de 2022 reste disponible


def test_indian_wells_wta_champs_matches_only_its_finals_edition(tmp_path):
    rows = pd.DataFrame([
        ("2026-03-15", "BNP Paribas Open", "The Final"),
        ("2026-11-09", "WTA Finals", "Round Robin"),
        ("2026-11-15", "WTA Finals", "The Final"),
    ], columns=["Date", "Tournament", "Round"]).assign(Winner="Andreeva M.", Loser="Svitolina E.")
    rows.to_excel(tmp_path / "wta_2026.xlsx", index=False)
    rows.iloc[[2]].assign(Date="2025-11-15").to_excel(tmp_path / "wta_2025.xlsx", index=False)
    provider = HistoricalOddsProvider(str(tmp_path))
    players = ("Mirra Andreeva", "Elina Svitolina")
    title = "Indian Wells WTA Champs"
    for label in (title, "2026 " + title, title + " (USA) - Hard Court"):
        row, first_won = provider.find_match_row(*players, 2026, "wta", label, "2026-11-15", "f")
        assert first_won and row["Tournament"] == "WTA Finals"
    assert provider.find_match_row(*players, 2026, "wta", title, "2026-03-15", "f") is None
    assert provider.find_match_row(*players, 2026, "wta", title, "2026-11-09", "f") is None
    assert provider.find_match_row(*players, 2025, "wta", title, "2025-11-15", "f") is None
    assert provider.find_match_row(*players, 2026, "wta", "Indian Wells", "2026-11-15", "f") is None


def test_reconstruction_ignores_target_future_and_scraped_stats():
    rows = _archive()
    prior = PointInTimeStats(rows.iloc[:2])
    all_dates = PointInTimeStats(rows)
    reference = build_archive_match(rows.iloc[2], prior)
    contaminated = MatchAnalysisData(
        match_url="test", surface="Hard", tournament="Adelaide",
        player_a=PlayerStats(name="Alcaraz C.", ranking=3, book_odds=1.5, odds_spread=99,
                             first_serve_pct=100, tournament_minutes=999),
        player_b=PlayerStats(name="Zverev A.", ranking=5, book_odds=2.7, win_pct_career=100),
        h2h=H2HMetrics(all_time=(100, 0), surface=(100, 0)),
    )
    rebuild_historical_match(contaminated, all_dates, pd.Timestamp("2023-01-05"))
    assert contaminated.h2h == reference.h2h
    assert contaminated.h2h.all_time == (50, 50)
    assert (contaminated.player_a, contaminated.player_b) == (reference.player_a, reference.player_b)
    first_match = build_archive_match(rows.iloc[0], all_dates)
    assert not first_match.has_sufficient_stats()


@pytest.mark.asyncio
async def test_crawler_scores_only_the_verified_archived_encounter(tmp_path, monkeypatch):
    rows = _archive()
    rows.to_excel(tmp_path / "atp_2023.xlsx", index=False)
    engine = BacktestEngine(HistoricalOddsProvider(str(tmp_path)), output_dir=str(tmp_path))
    html = """<div class="breadcrumbs"><a href="/tournament/123/2023-adelaide">Adelaide</a></div>
        <h1 class="profile-title">Alexander Zverev</h1><h1 class="profile-title">Carlos Alcaraz</h1>
        <div class="match-time">On court at 2023-01-05 13:15 GMT</div>
        <div class="h2h-matches">999 post-match wins</div>"""
    fetch = AsyncMock(return_value=html)
    monkeypatch.setattr("backtest.run_backtest.fetch_with_retry", fetch)
    url = "https://tennisinsight.com/match/123987/2023-adelaide/f/alexander-zverev-vs-carlos-alcaraz"
    stats = PointInTimeStats(rows)
    args = (None, url, "Adelaide", "123", stats, asyncio.Semaphore(2), engine, 2023, "atp")
    result = await _analyze_single_match(*args)
    before_fixture = build_archive_match(rows.iloc[2], PointInTimeStats(rows.iloc[:2]), a_is_winner=False)
    assert result.match_data["excel_j1"] == before_fixture.player_a.model_odds
    assert result.match_data["book_j1"] == 2.7
    assert result.match_data["winner"] == "Carlos Alcaraz"
    assert result.match_data["date"] == "2023-01-05"
    fetch.assert_awaited_once_with(None, url)
    # La seconde URL de l'archive et une date absente de la page ne produisent pas de deuxième pari.
    assert await _analyze_single_match(*args) is None
    fetch.return_value = html.replace("2023-01-05 ", "")
    assert await _analyze_single_match(*args) is None
    assert len(engine.results) == 1


@pytest.mark.asyncio
async def test_old_sheet_only_identifies_players_for_offline_consolidation(tmp_path):
    import openpyxl
    from backtest.consolidate_january import consolidate_january

    data = tmp_path / "data"
    data.mkdir()
    rows = _archive()
    rows.to_excel(data / "atp_2023.xlsx", index=False)
    folder = tmp_path / "January" / "2023_Adelaide_ATP_250"
    folder.mkdir(parents=True)
    workbook = openpyxl.Workbook()
    workbook.active.append(["", "Alexander Zverev", "Carlos Alcaraz"])
    workbook.active.cell(24, 2, 999)
    workbook.active.cell(24, 3, 0.1)
    workbook.save(folder / "future_generation_date.xlsx")
    workbook.close()
    out = tmp_path / "results"
    await consolidate_january(base_dir=str(folder.parent), data_dir=str(data), output_dir=str(out))
    path = out / "january_2023_consolidated_backtest.xlsx"
    record = pd.read_excel(path, sheet_name="Matches").iloc[0]
    reference = build_archive_match(rows.iloc[2], PointInTimeStats(rows.iloc[:2]), a_is_winner=False)
    assert record["excel_j1"] == reference.player_a.model_odds
    assert record["excel_j2"] == reference.player_b.model_odds
    assert record["date"] == "2023-01-05"
    provenance = pd.read_excel(path, sheet_name="Archives").iloc[0]
    assert Path(out, "archives", provenance["snapshot"], provenance["archive"]).is_file()
