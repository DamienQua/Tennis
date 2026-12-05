"""Règlement à partir des résultats du match et suivi des cotes avant son début."""

import asyncio
import logging
import re
from typing import TYPE_CHECKING, Optional, Tuple

import aiohttp
from bs4 import BeautifulSoup
from core.models import MatchAnalysisData, PlayerStats
from core.tournament_extractor import _strip_noise_blocks, check_match_prematch_status
from data_providers.odds_match import odds_match
from utils.helpers import extract_match_id, normalize_text
from utils.player_identity import resolve_name

if TYPE_CHECKING:
    from core.database import TennisDatabase

logger = logging.getLogger(__name__)
_STATS_URL = "https://tennisinsight.com/wp-admin/admin-ajax.php"
_LIVE_MARKERS = ("in progress", "live now", "live score")
_DEF_RE = re.compile(r"\s+(?:d\.|def\.|defeated)\s+", re.IGNORECASE)
_SCORE_OR_END = re.compile(r"\b(?:\d{1,2}-\d{1,2}|w/o|walkover|ret(?:\.|ired)?)\b", re.I)
_SET_SCORE = re.compile(r"\b(\d{1,2})-(\d{1,2})\b")
_MAIN_RESULTS = ".match-preview-header, .match-header, .match-result, .result-banner, .match-score"
Outcome = Tuple[Optional[str], bool]


def _is_match_live(text: str) -> bool:
    return any(marker in text.lower() for marker in _LIVE_MARKERS)


def _is_void_outcome(text: str) -> bool:
    """Rembourse les forfaits et les abandons avant le premier set complet."""
    low = text.lower()
    if "w/o" in low or "walkover" in low:
        return True
    if not re.search(r"\bret(?:ired)?\b", low):
        return False
    for a, b in _SET_SCORE.findall(low):
        high, low_games = sorted((int(a), int(b)), reverse=True)
        if (high >= 6 and high - low_games >= 2) or (high == 7 and low_games == 6):
            return False
    return True


def _page_soup(html: str) -> BeautifulSoup:
    soup = _strip_noise_blocks(BeautifulSoup(html or "", "lxml"))
    # Même une classe officielle citée dans un commentaire n'est pas un résultat.
    for node in soup.select('[class*="comment" i], [class*="insight-entry" i], .insights, .user-insight'):
        node.decompose()
    return soup


def _result_from_text(text: str, players: tuple[str, str], score: str) -> Outcome:
    """N'accepte un résultat que si ses deux côtés désignent les deux participants."""
    for delimiter in _DEF_RE.finditer(text):
        left = text[:delimiter.start()].rsplit(":", 1)[-1].strip()
        right = _SCORE_OR_END.split(text[delimiter.end():], maxsplit=1)[0].strip()
        winner = resolve_name(left, players, allow_surname=True)
        loser = resolve_name(right, players, allow_surname=True)
        if winner and loser and winner != loser:
            return winner, _is_void_outcome(f"{text} {score}")
    return None, False


def _outcome_from_nodes(nodes, players: tuple[str, str], score: str) -> Outcome:
    results = {_result_from_text(node.get_text(" ", strip=True), players, score) for node in nodes}
    results.discard((None, False))
    return results.pop() if len(results) == 1 else (None, False)


def _score_text(soup: BeautifulSoup) -> str:
    return " ".join(node.get_text(" ", strip=True) for node in soup.select(".match-score"))


def _page_result(soup: BeautifulSoup, players: tuple[str, str]) -> Outcome:
    return _outcome_from_nodes(soup.select(_MAIN_RESULTS), players, _score_text(soup))


def _parse_match_outcome(html: str, player_a: str = "", player_b: str = "") -> Outcome:
    """Lecture des seuls blocs dédiés de la page, sans inférence par ordre d'affichage."""
    return _page_result(_page_soup(html), (player_a, player_b))


async def _stats_result(
    session: aiohttp.ClientSession, match_id: str, players: tuple[str, str], page_score: str
) -> Outcome:
    async with session.post(_STATS_URL, data={"action": "showMatchStats", "matchID": match_id}) as resp:
        if resp.status != 200:
            return None, False
        soup = BeautifulSoup(await resp.text(), "lxml")
    # Le serveur peut répondre 200 avec un panneau vide, expiré ou pour un autre match.
    panel = soup.find(id=f"modal-match-stats-{match_id}")
    if not panel:
        return None, False
    header = panel.select_one(".match-stats .modal-body .col-xs-12.text-center")
    if not header:
        return None, False
    scores = [node.get_text(" ", strip=True) for node in header.find_all("h4", recursive=False)]
    return _outcome_from_nodes(header.find_all("h3", recursive=False), players, " ".join([page_score, *scores]))


async def _refresh_clv_for_pending(
    session: aiohttp.ClientSession, db: "TennisDatabase", bet: dict
) -> None:
    temp_match = MatchAnalysisData(
        match_url=bet["match_url"],
        player_a=PlayerStats(name=bet["player_a"]),
        player_b=PlayerStats(name=bet["player_b"]),
    )
    await odds_match(temp_match, session=session)
    is_p1 = normalize_text(bet["selected_player"]) == normalize_text(bet["player_a"])
    latest_odds = temp_match.player_a.book_odds if is_p1 else temp_match.player_b.book_odds
    if latest_odds > 1.0:
        db.update_closing_odds(bet["match_url"], latest_odds)


async def _check_single_bet(
    session: aiohttp.ClientSession, db: "TennisDatabase", bet: dict
) -> bool:
    url = bet["match_url"]
    try:
        async with session.get(url) as resp:
            if resp.status != 200:
                return False
            soup = _page_soup(await resp.text())
        # Un score partiel dans .match-score ne doit pas masquer un marqueur live explicite.
        if any(_is_match_live(n.get_text(" ", strip=True)) for n in soup.select(_MAIN_RESULTS + ", .match-time")):
            return False
        prematch, status = check_match_prematch_status(soup, None)
        if prematch:
            await _refresh_clv_for_pending(session, db, bet)
            return False
        if status == "match_live":
            return False

        players = bet["player_a"], bet["player_b"]
        winner, is_void = _page_result(soup, players)
        if not winner and status == "match_finished":
            match_id = extract_match_id(url)
            if match_id:
                winner, is_void = await _stats_result(session, match_id, players, _score_text(soup))
        if winner and db.settle_bet(url, winner, is_void=is_void):
            logger.info("Résultat enregistré pour %s : %s%s", url, winner, " (remboursé)" if is_void else "")
            return True
    except (aiohttp.ClientError, asyncio.TimeoutError) as err:
        logger.warning("Impossible de vérifier %s : %s", url, err)
    return False


async def update_pending_results(
    session: aiohttp.ClientSession, db: "TennisDatabase"
) -> int:
    """Parcourt les paris en attente, met à jour CLV et règle les matchs terminés."""
    pending = db.get_pending_bets()
    if not pending:
        print("Aucun pari en attente de résultat.")
        return 0

    results = await asyncio.gather(
        *(_check_single_bet(session, db, bet) for bet in pending)
    )
    settled_count = sum(1 for r in results if r)
    db.export_bets_to_excel()

    roi_stats = db.get_roi_summary()
    print(
        f"Bilan ROI : {roi_stats['settled']} pari(s) réglé(s) | "
        f"Winrate : {roi_stats['winrate']}% | Profit : {roi_stats['profit']:+.2f}u | "
        f"ROI : {roi_stats['roi']:+.2f}% | CLV Moy : {roi_stats['avg_clv']:+.2f}%"
    )
    return settled_count
