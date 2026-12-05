"""Orchestration asynchrone complète de l'analyse d'un match de tennis."""

import asyncio
import logging
import time
from collections.abc import Mapping
from typing import Any, Dict, List, Optional
import aiohttp
from bs4 import BeautifulSoup

from analysis.compare_indice import compare_indice
from analysis.compare_players import compare_players
from analysis.h2h_table import h2h_table, MatchContext
from analysis.indice_confiance import indice_confiance
from analysis.last_matchs import last_matchs
from core.database import TennisDatabase
from core.models import MatchAnalysisData
from core.player_extractor import extract_player_ids, extract_player_names
from core.tournament_extractor import (
    TournamentCatalog,
    check_match_prematch_status,
    determine_tournament_and_surface,
    parse_tournament_heading,
    parse_player_rankings,
    tournament_link,
    who_is_favorite,
)
from data_providers.elo_matcher import EloMatcher
from data_providers.odds_match import odds_match, update_model_favorite
from strategy.alpha_strategy import evaluate_alpha_strategy
from strategy.generate_match_xlsx import generate_match_xlsx
from utils.helpers import canonicalize_match_url, fetch_with_retry

logger = logging.getLogger(__name__)
ADMIN_URL = "https://tennisinsight.com/wp-admin/admin-ajax.php"

SESSION_BETS: List[Dict[str, Any]] = []


def get_session_bets() -> List[Dict[str, Any]]:
    """Retourne une copie des paris Alpha 5+ détectés pendant la session."""
    return list(SESSION_BETS)


def clear_session_bets() -> None:
    """Réinitialise la liste en mémoire des paris de la session."""
    SESSION_BETS.clear()


async def fetch_data(
    session: aiohttp.ClientSession, url: str, method: str = "get", data: Any = None
) -> str:
    """Exécute une requête HTTP avec tentatives de reprise."""
    return await fetch_with_retry(
        session, url, method=method, data=data, attempts=3, backoff_step=1.0
    )


async def _fetch_match_soups(
    session: aiohttp.ClientSession, match_url: str
) -> Optional[Dict[str, Any]]:
    """Télécharge et parse la page principale et le panneau overview avec reprise sur DOM incomplet."""
    if not match_url or "match/" not in match_url:
        logger.warning("URL de match invalide : %s", match_url)
        return None
    parts = match_url.split("match/")[1].split("/")
    match_id = parts[0] if parts else ""
    if not match_id:
        return None

    overview_req = {"action": "lazyLoadPanes", "pane": "overview", "matchID": match_id}
    html_main = ""
    overview_html = ""

    for attempt in range(2):
        html_main, overview_html = await asyncio.gather(
            fetch_data(session, match_url),
            fetch_data(session, ADMIN_URL, "post", overview_req),
        )
        soup_main = BeautifulSoup(html_main, "lxml")
        soup_overview = BeautifulSoup(overview_html, "lxml")
        p_a_id, p_b_id = extract_player_ids(
            html_main, soup_main, overview_html, soup_overview
        )
        if p_a_id and p_b_id:
            return {
                "match_id": match_id,
                "soup_main": soup_main,
                "soup_overview": soup_overview,
                "ids": (p_a_id, p_b_id),
            }
        if attempt == 0:
            await asyncio.sleep(1.5)

    logger.warning(
        "Identifiants joueurs introuvables pour %s (len_main=%d, len_overview=%d)",
        match_url,
        len(html_main),
        len(overview_html),
    )
    return None


async def _tournament_metadata(session, match_url, tournaments, soup_main):
    """Relie le match à sa fiche tournoi via le fil d’Ariane de la rencontre."""
    for anchor in soup_main.select('.breadcrumbs a[href*="/tournament/"]'):
        link = tournament_link(anchor["href"])
        if not link:
            continue
        if isinstance(tournaments, Mapping):
            cached = parse_tournament_heading(tournaments.get(link, ""))
            if cached:
                return cached
        page = BeautifulSoup(await fetch_data(session, link), "lxml")
        for heading in page.select(".breadcrumbs .current"):
            metadata = parse_tournament_heading(heading.get_text(" ", strip=True))
            if metadata:
                return metadata
        # Le lien porté par le match fait foi. Une fiche illisible ne justifie
        # pas de reprendre le titre d'une autre entrée du calendrier.
        return None
    if isinstance(tournaments, Mapping):
        return parse_tournament_heading(tournaments.get(match_url, ""))
    name, surface = determine_tournament_and_surface(match_url, tournaments)
    return (name, surface) if surface else None


def _populate_metadata(
    match: MatchAnalysisData,
    metadata: tuple[str, str],
    soup_main: BeautifulSoup,
    soup_overview: BeautifulSoup,
) -> None:
    """Remplit les métadonnées tournoi, surface, noms et classements."""
    match.tournament, match.surface = metadata
    name_a, name_b = extract_player_names(
        soup_main, match.match_url, soup_overview.text
    )
    match.player_a.name = name_a
    match.player_b.name = name_b
    rankings = parse_player_rankings(soup_overview)
    match.player_a.ranking, match.player_b.ranking = rankings[0], rankings[1]


def _populate_elo_ratings(elo_data: str, match: MatchAnalysisData) -> None:
    """Associe les classements ELO par surface avant le calcul des cotes modèle."""
    if not elo_data:
        return
    elo_a, elo_b = EloMatcher.find_elo_ratings(
        elo_data, match.player_a.name, match.player_b.name, match.surface
    )
    try:
        if elo_a:
            match.player_a.elo = float(elo_a)
    except ValueError:
        pass
    try:
        if elo_b:
            match.player_b.elo = float(elo_b)
    except ValueError:
        pass


async def _run_analysis_phases(
    session: aiohttp.ClientSession,
    header: dict,
    parsed: Dict[str, Any],
    match: MatchAnalysisData,
) -> None:
    """Exécute motivation, forme récente et H2H en parallèle."""
    today = time.time()
    book_pair = (match.player_a.book_odds, match.player_b.book_odds)
    favorite = who_is_favorite(parsed["soup_overview"], book_odds=book_pair)
    id_a, id_b = parsed["ids"]
    m_id = parsed["match_id"]

    await asyncio.gather(
        indice_confiance(
            session=session,
            admin_url=ADMIN_URL,
            player_id=id_a,
            match_id=m_id,
            surface=match.surface,
            flag=0,
            choix="Motivation",
            confidence=match.confidence,
        ),
        indice_confiance(
            session=session,
            admin_url=ADMIN_URL,
            player_id=id_b,
            match_id=m_id,
            surface=match.surface,
            flag=1,
            choix="Motivation",
            confidence=match.confidence,
        ),
        last_matchs(session, today, match, ADMIN_URL, id_a, m_id, 0, favorite),
        last_matchs(session, today, match, ADMIN_URL, id_b, m_id, 1, favorite),
    )
    ctx = MatchContext(match.surface, ADMIN_URL, header, m_id)
    await h2h_table(parsed["soup_overview"], match, session, ctx)


def _evaluate_and_record_strategy(
    match: MatchAnalysisData, db: Optional[TennisDatabase]
) -> None:
    """Évalue la stratégie Alpha 5+ et enregistre le pari dans SQLite."""
    alpha_res = evaluate_alpha_strategy(match)
    logger.info("  %s", alpha_res["summary"])

    if alpha_res.get("bet_recommended"):
        inserted = db.save_bet(match, alpha_res) if db else True
        if inserted:
            SESSION_BETS.append({
                "tournament": match.tournament,
                "surface": match.surface,
                "player1": match.player_a.name,
                "player2": match.player_b.name,
                "selected_player": alpha_res["selected_player"],
                "book_odds": alpha_res["book_odds"],
                "model_odds": alpha_res["model_odds"],
                "model_prob": alpha_res["model_prob"],
                "ev_percent": alpha_res["ev_percent"],
                "elo_diff": alpha_res["elo_diff"],
                "kelly_stake_pct": alpha_res["kelly_stake_pct"],
                "match_url": match.match_url,
            })


async def analyze_match(
    session: aiohttp.ClientSession,
    header: dict,
    match_url: str,
    tournaments: TournamentCatalog,
    elo_data: str,
    db: Optional[TennisDatabase] = None,
    enforce_prematch: bool = True,
) -> Optional[MatchAnalysisData]:
    """Point d'entrée complet d'analyse d'un match."""
    canon_url = canonicalize_match_url(match_url)
    parsed = await _fetch_match_soups(session, canon_url)
    if not parsed:
        return None

    if enforce_prematch:
        is_prematch, reason = check_match_prematch_status(
            parsed["soup_main"], parsed["soup_overview"]
        )
        if not is_prematch:
            logger.info("Match ignoré (hors pré-match : %s) : %s", reason, canon_url)
            return None

    match = MatchAnalysisData(match_url=canon_url)
    metadata = await _tournament_metadata(session, canon_url, tournaments, parsed["soup_main"])
    if metadata is None:
        logger.warning("Match ignoré : tournoi ou surface non vérifiés pour %s", canon_url)
        return None
    _populate_metadata(match, metadata, parsed["soup_main"], parsed["soup_overview"])
    _populate_elo_ratings(elo_data, match)

    await odds_match(match, session=session)
    await _run_analysis_phases(session, header, parsed, match)
    compare_players(match)
    update_model_favorite(match)
    compare_indice(match)
    _evaluate_and_record_strategy(match, db)
    await asyncio.to_thread(generate_match_xlsx, match)
    return match
