"""Script d'exécution de backtests historiques via crawling TennisInsight (ELO historiques)."""

import asyncio
import os
import sys
import re
from urllib.parse import urlsplit
from typing import Any, Dict, List, Optional

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import aiohttp
import pandas as pd
from bs4 import BeautifulSoup
from backtest.archive_match import rebuild_historical_match as _apply_historical_elo_and_recompute
from backtest.archive_snapshot import ArchiveSnapshot
from backtest.historical_odds import HistoricalOddsProvider
from backtest.backtest_engine import BacktestEngine, print_backtest_summary
from backtest.point_in_time_stats import PointInTimeStats
from backtest.tournament_crawler import TournamentCrawler
from core.player_extractor import PlayerExtractor
from core.tournament_extractor import extract_match_status_blocks
from utils.helpers import extract_match_id, fetch_with_retry
from main import login

os.environ.pop("SSLKEYLOGFILE", None)

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    )
}

JANUARY_2023_TOURNAMENTS = [
    ("23793", "2023 Pune ATP 250", "atp"),
    ("23792", "2023 Adelaide 1 ATP 250", "atp"),
    ("23803", "2023 Auckland ATP 250", "atp"),
    ("23806", "2023 Adelaide 2 ATP 250", "atp"),
    ("23814", "2023 Australian Open ATP Slam", "atp"),
    ("23790", "2023 Adelaide 1 WTA 500", "wta"),
    ("23791", "2023 Auckland WTA 250", "wta"),
    ("23804", "2023 Hobart WTA 250", "wta"),
    ("23805", "2023 Adelaide 2 WTA 500", "wta"),
    ("23815", "2023 Australian Open WTA Slam", "wta"),
    ("23831", "2023 Hua Hin WTA 250", "wta"),
    ("23832", "2023 Lyon WTA 250", "wta"),
]


__all__ = ["run_tournament_backtest", "run_january_2023_backtest", "_apply_historical_elo_and_recompute"]


def _load_historical_stats(gender: str, data_dir: str = "backtest/data") -> PointInTimeStats:
    """Charge les classeurs locaux (compatibilité des outils d'analyse)."""
    from pathlib import Path
    frames = [pd.read_excel(path) for path in sorted(Path(data_dir).glob(f"{gender}_[0-9][0-9][0-9][0-9].xlsx"))]
    return PointInTimeStats(pd.concat(frames, ignore_index=True) if frames else pd.DataFrame())


def _match_metadata(html: str, match_url: str, tournament_id: str):
    """Lit seulement l'identité, le tour et la date ; aucune statistique issue de la page."""
    soup = BeautifulSoup(html, "lxml")
    breadcrumb = soup.select_one(".breadcrumbs a[href*='/tournament/']")
    if not breadcrumb or f"/tournament/{tournament_id}/" not in breadcrumb.get("href", ""):
        return None
    names = PlayerExtractor._names_from_title(soup)
    path_parts = urlsplit(match_url).path.strip("/").split("/")
    if not names or len(path_parts) != 5 or not extract_match_id(match_url):
        return None
    dates = set()
    for block in extract_match_status_blocks(soup)["time"]:
        dated = re.search(r"\b(\d{4}-\d{2}-\d{2})[T ]\d{2}:\d{2}", block)
        if dated:
            dates.add(dated.group(1))
    if len(dates) != 1:
        return None
    return (*names, dates.pop(), path_parts[-2])


async def _analyze_single_match(
    session: aiohttp.ClientSession, match_url: str, tour_name: str, tournament_id: str,
    stats_engine: PointInTimeStats, semaphore: asyncio.Semaphore, engine: BacktestEngine,
    year: int, gender: str,
) -> Optional[Any]:
    async with semaphore:
        html = await fetch_with_retry(session, match_url)
    info = _match_metadata(html, match_url, tournament_id) if html else None
    if info is None:
        return None
    a, b, day, rnd = info
    return engine.process_archive_fixture(
        match_url, a, b, tour_name, year, gender, stats_engine, match_date=day, round_name=rnd,
    )


async def _run_matches_batch(
    session: aiohttp.ClientSession,
    matches: List[str],
    tname: str,
    tournament_id: str,
    stats_engine: PointInTimeStats,
    semaphore: asyncio.Semaphore,
    engine: BacktestEngine,
    year: int = 2023,
    gender: str = "atp",
) -> None:
    tasks = [
        _analyze_single_match(
            session, m_url, tname, tournament_id, stats_engine, semaphore, engine, year, gender
        )
        for m_url in matches
    ]
    await asyncio.gather(*tasks)


async def run_tournament_backtest(
    tournament_id: str,
    tournament_name: str,
    year: int = 2023,
    gender: str = "atp",
    max_concurrency: int = 3,
    strategy_mode: str = "alpha_5_plus",
    *, data_dir: str = "backtest/data", output_dir: str = "backtest/results",
) -> Dict[str, Any]:
    """Exécute le backtest pour un tournoi spécifique avec ELO historiques."""
    crawler = TournamentCrawler()
    snapshot = ArchiveSnapshot.capture(data_dir, output_dir, (gender,), year)
    engine = BacktestEngine(HistoricalOddsProvider(str(snapshot.directory)), output_dir=output_dir,
                            strategy_mode=strategy_mode)
    semaphore = asyncio.Semaphore(max_concurrency)
    stats_engine = PointInTimeStats(snapshot.load(gender))

    async with aiohttp.ClientSession(headers=DEFAULT_HEADERS) as session:
        await login(session)
        print(f"=== Starting Backtest for: {tournament_name} ({year}) ===")
        matches = await crawler.fetch_tournament_matches(session, tournament_id)
        print(f"Found {len(matches)} matches in tournament.\n")
        await _run_matches_batch(
            session, matches, tournament_name, tournament_id, stats_engine, semaphore, engine, year, gender
        )

    summary = engine.evaluator.get_summary()
    report_file = f"{tournament_name.replace(' ', '_').lower()}_{year}_backtest.xlsx"
    saved_path = engine.export_summary(report_file, snapshot=snapshot)
    print_backtest_summary(
        summary,
        len(engine.results),
        saved_path,
        title=f"BACKTEST SUMMARY: {tournament_name} ({year})",
    )
    return summary


async def _run_january_tournaments(
    session: aiohttp.ClientSession,
    crawler: TournamentCrawler,
    engine: BacktestEngine,
    semaphore: asyncio.Semaphore,
    stats_engines: dict[str, PointInTimeStats],
) -> None:
    for tid, tname, gender in JANUARY_2023_TOURNAMENTS:
        print(f"\n>>> Début analyse : {tname} ({gender.upper()}) <<<")
        stats_engine = stats_engines[gender]
        matches = await crawler.fetch_tournament_matches(session, tid)
        print(f"Matchs trouvés : {len(matches)}")
        await _run_matches_batch(
            session, matches, tname, tid, stats_engine, semaphore, engine, year=2023, gender=gender
        )


async def run_january_2023_backtest(
    max_concurrency: int = 3, strategy_mode: str = "alpha_5_plus",
    *, data_dir: str = "backtest/data", output_dir: str = "backtest/results",
) -> Dict[str, Any]:
    """Exécute le backtest consolidé sur tous les tournois de janvier 2023 (ELO historiques)."""
    crawler = TournamentCrawler()
    snapshot = ArchiveSnapshot.capture(data_dir, output_dir, ("atp", "wta"), 2023)
    engine = BacktestEngine(HistoricalOddsProvider(str(snapshot.directory)), output_dir=output_dir,
                            strategy_mode=strategy_mode)
    semaphore = asyncio.Semaphore(max_concurrency)
    stats_engines = {gender: PointInTimeStats(snapshot.load(gender)) for gender in ("atp", "wta")}

    async with aiohttp.ClientSession(headers=DEFAULT_HEADERS) as session:
        await login(session)
        print("=" * 60)
        print("LANCEMENT DU BACKTEST CONSOLIDÉ - JANVIER 2023 (ATP & WTA)")
        print(f"Total tournois au programme : {len(JANUARY_2023_TOURNAMENTS)}")
        print("=" * 60 + "\n")
        await _run_january_tournaments(session, crawler, engine, semaphore, stats_engines)

    summary = engine.evaluator.get_summary()
    saved_path = engine.export_summary("january_2023_consolidated_backtest.xlsx", snapshot=snapshot)
    print_backtest_summary(
        summary,
        len(engine.results),
        saved_path,
        title="BILAN CONSOLIDÉ - JANVIER 2023 (ATP & WTA)",
    )
    return summary


if __name__ == "__main__":
    asyncio.run(run_january_2023_backtest(max_concurrency=3))
