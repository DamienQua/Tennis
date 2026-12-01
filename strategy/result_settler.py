"""Vérification automatique des résultats, forfaits/abandons et CLV."""

import asyncio
import logging
import re
from typing import TYPE_CHECKING, List, Optional, Tuple
import aiohttp
from bs4 import BeautifulSoup
from core.models import MatchAnalysisData, PlayerStats
from core.player_extractor import PlayerExtractor
from core.tournament_extractor import (
    _strip_noise_blocks,
    check_match_prematch_status,
    extract_match_status_blocks,
)
from data_providers.odds_match import odds_match
from utils.helpers import normalize_text

if TYPE_CHECKING:
    from core.database import TennisDatabase

logger = logging.getLogger(__name__)

_LIVE_MARKERS = ("in progress", "live now", "live score")
_DEF_RE = re.compile(r"\b(?:def\.(?=\s|$)|defeated\b)", re.IGNORECASE)
_SCORE_RE = re.compile(r"(?:\b\d{1,2}-\d{1,2}\b|\bw/o\b|\bwalkover\b|\bret\.)", re.IGNORECASE)


def _full_name_variants(player_name: str) -> Tuple[str, ...]:
    """Retourne les variantes nom complet (original + alias), sans patronyme isolé."""
    raw = (player_name or "").strip()
    if not raw:
        return ()
    alias = PlayerExtractor.PLAYER_ALIASES.get(raw, raw)
    variants = []
    for name in (raw, alias):
        norm = normalize_text(name)
        if norm and norm not in variants:
            variants.append(norm)
    return tuple(variants)


def _surname(player_name: str) -> str:
    parts = normalize_text(player_name).split()
    return parts[-1] if parts else ""


def _initial_surname_variants(player_name: str) -> Tuple[str, ...]:
    """Retourne les formes abrégées type 'f cerundolo' / 'j m cerundolo'."""
    parts = normalize_text(player_name).split()
    if len(parts) < 2:
        return ()
    sur = parts[-1]
    variants = [f"{parts[0][0]} {sur}"]
    if len(parts) >= 3:
        initials = " ".join(p[0] for p in parts[:-1])
        variants.append(f"{initials} {sur}")
    return tuple(dict.fromkeys(variants))


def _variants_in_segment(variants: Tuple[str, ...], segment: str) -> bool:
    norm_seg = normalize_text(segment).replace(".", " ")
    norm_seg = re.sub(r"\s+", " ", norm_seg).strip()
    for variant in variants:
        if variant and re.search(rf"\b{re.escape(variant)}\b", norm_seg):
            return True
    return False


def _extract_outcome_segments(soup: BeautifulSoup) -> Tuple[List[str], List[str]]:
    """Extrait les blocs candidats de résultat et les textes .match-score sans H2H/sidebars."""
    blocks = extract_match_status_blocks(soup)
    candidates: List[str] = []
    seen: set[str] = set()

    def _add(txt: str) -> None:
        cleaned = (txt or "").strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            candidates.append(cleaned)

    for txt in (*blocks["header"], *blocks["score"], *blocks["time"]):
        _add(txt)

    # Cherche aussi un résultat 'def.'/'defeated' dans le contenu principal nettoyé
    # (couvre le cas d'un résultat adjacent à l'en-tête joueur ou hors match-preview-header)
    clean_soup = _strip_noise_blocks(soup)
    for node in clean_soup.find_all(string=_DEF_RE):
        parent = node.parent
        for elem in (parent, getattr(parent, "parent", None)):
            if not elem or elem.name in ("body", "html", "[document]"):
                continue
            txt = elem.get_text(" ", strip=True)
            if txt and len(txt) <= 1000:
                _add(txt)

    if not candidates:
        fallback = clean_soup.get_text(" ", strip=True)[:2000]
        if fallback:
            _add(fallback)

    return candidates, blocks["score"]


def _is_match_live(text: str) -> bool:
    """Détecte si la rencontre est actuellement en cours afin de préserver la CLV pré-match."""
    low = (text or "").lower()
    return any(marker in low for marker in _LIVE_MARKERS)


def _is_void_outcome(text: str) -> bool:
    """Détecte un forfait (w/o) ou un abandon avant la fin du 1er set."""
    low = (text or "").lower()
    if "w/o" in low or "walkover" in low:
        return True
    if "ret." in low or "retired" in low:
        completed_sets = re.findall(r"\b(?:6-[0-4]|7-[56]|[0-4]-6|[56]-7)\b", text)
        return len(completed_sets) == 0
    return False


def _extract_fallback_winner(before_segment: str) -> Optional[str]:
    """Extrait le nom Unicode du vainqueur juste avant 'def.'/'defeated'."""
    cleaned = re.sub(r"[\(\[][^)\]]*[\)\]]", " ", before_segment).strip()
    match_name = re.search(
        r"([^\W\d_][\w'\-\.]*(?:\s+[^\W\d_][\w'\-\.]*){0,3})\s*$",
        cleaned,
        flags=re.UNICODE,
    )
    return match_name.group(1).strip() if match_name else None


def _resolve_winner_from_pair(
    before: str, after: str, player_a: str, player_b: str
) -> Optional[str]:
    """Identifie le vainqueur sans ambiguïté (priorité noms complets, rejet si homonymie ambiguë)."""
    seg_before = before[-120:]
    seg_after = after[:120]

    a_full_b = _variants_in_segment(_full_name_variants(player_a), seg_before)
    b_full_b = _variants_in_segment(_full_name_variants(player_b), seg_before)
    if a_full_b and not b_full_b:
        return player_a
    if b_full_b and not a_full_b:
        return player_b
    if a_full_b and b_full_b:
        return None

    a_init_b = _variants_in_segment(_initial_surname_variants(player_a), seg_before)
    b_init_b = _variants_in_segment(_initial_surname_variants(player_b), seg_before)
    if a_init_b and not b_init_b:
        return player_a
    if b_init_b and not a_init_b:
        return player_b
    if a_init_b and b_init_b:
        return None

    sur_a, sur_b = _surname(player_a), _surname(player_b)
    if not sur_a or not sur_b or sur_a == sur_b:
        return None

    a_sur_b = _variants_in_segment((sur_a,), seg_before)
    b_sur_b = _variants_in_segment((sur_b,), seg_before)
    a_sur_a = _variants_in_segment((sur_a,), seg_after)
    b_sur_a = _variants_in_segment((sur_b,), seg_after)

    if a_sur_b and not b_sur_b and (b_sur_a or not a_sur_a):
        return player_a
    if b_sur_b and not a_sur_b and (a_sur_a or not b_sur_a):
        return player_b
    return None


def _resolve_winner_from_winner_marker(
    soup: BeautifulSoup, player_a: str, player_b: str
) -> Optional[str]:
    """Identifie un vainqueur via une balise DOM dédiée (.winner/.won) lorsque match-score existe."""
    if not player_a or not player_b:
        return None
    clean_soup = _strip_noise_blocks(soup)
    winner_nodes = clean_soup.find_all(
        class_=lambda c: bool(c)
        and any(
            tok in ("winner", "match-winner", "player-winner", "won")
            for tok in (c if isinstance(c, list) else str(c).split())
        )
    )
    matched: set[str] = set()
    for node in winner_nodes:
        txt = node.get_text(" ", strip=True)
        resolved = _resolve_winner_from_pair(txt, "", player_a, player_b)
        if resolved:
            matched.add(resolved)
    return next(iter(matched)) if len(matched) == 1 else None


def _parse_match_outcome(
    html: str, player_a: str = "", player_b: str = ""
) -> Tuple[Optional[str], bool]:
    """Retourne (nom_vainqueur, is_void) si le match est terminé, sinon (None, False)."""
    soup = BeautifulSoup(html or "", "lxml")
    segments, score_texts = _extract_outcome_segments(soup)
    combined_score_ctx = " ".join(score_texts)

    for seg in segments:
        def_match = _DEF_RE.search(seg)
        if not def_match:
            continue
        before = seg[:def_match.start()].strip()
        after = seg[def_match.end():].strip()
        is_void = _is_void_outcome(f"{seg} {combined_score_ctx}")

        if player_a and player_b:
            winner = _resolve_winner_from_pair(before, after, player_a, player_b)
            if winner:
                return winner, is_void
            continue

        winner = _extract_fallback_winner(before[-120:])
        if winner:
            return winner, is_void

    if any(_SCORE_RE.search(s) for s in score_texts):
        marker_winner = _resolve_winner_from_winner_marker(soup, player_a, player_b)
        if marker_winner:
            return marker_winner, _is_void_outcome(combined_score_ctx)

    return None, False


async def _refresh_clv_for_pending(
    session: aiohttp.ClientSession, db: "TennisDatabase", bet: dict
) -> None:
    """Met à jour la cote de clôture et la CLV tant que le match n'a pas débuté."""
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
            html = await resp.text()

        winner, is_void = _parse_match_outcome(
            html, player_a=bet.get("player_a", ""), player_b=bet.get("player_b", "")
        )
        if winner:
            db.settle_bet(url, winner, is_void=is_void)
            status_lbl = (
                "Remboursé (w/o ou ret. 1er set)" if is_void else f"Vainqueur : {winner}"
            )
            logger.info("Résultat mis à jour : %s -> %s", url, status_lbl)
            return True

        soup = BeautifulSoup(html, "lxml")
        is_prematch, _ = check_match_prematch_status(soup, None)
        if is_prematch:
            await _refresh_clv_for_pending(session, db, bet)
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
