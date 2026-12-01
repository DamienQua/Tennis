"""Récupération asynchrone des cotes bookmakers depuis OddsPortal (Singles à venir)."""

import asyncio
import html as html_lib
import json
import re
from typing import Any, List, Optional, Tuple
from urllib.parse import quote
import aiohttp
from core.models import MatchAnalysisData
from utils.helpers import normalize_text

ODDS_TIMEOUT_SECONDS = 6.0

_ESCAPED_JSON_MARKER_RE = re.compile(
    r'\\"(?:home-name|away-name|isFinished|isLive|status)\\"', re.IGNORECASE
)
_HOME_NAME_KEY_RE = re.compile(r'"home-name"\s*:')
_EXCLUDED_BOOL_KEYS = {"isfinished", "is_finished", "finished", "islive", "is_live", "live"}
_EXCLUDED_STATUS_KEYS = {"status", "event-stage-name", "stage", "eventstatus"}
_EXCLUDED_STATUS_VALUES = {
    "finished",
    "live",
    "in progress",
    "in-progress",
    "ended",
    "cancelled",
    "canceled",
    "postponed",
    "abandoned",
    "retired",
    "walkover",
}
_FINISHED_TEXT_RE = re.compile(
    r'"(?:isFinished|is_finished|isLive|is_live)"\s*:\s*(?:true|"true"|1)\b'
    r'|"(?:status|event-stage-name)"\s*:\s*"(?:finished|live|in progress|ended)"',
    re.IGNORECASE,
)


class _JsonObj:
    """Conteneur JSON préservant les clés répétées (ex: maxOdds multiple)."""

    __slots__ = ("pairs",)

    def __init__(self, pairs: List[Tuple[str, Any]]) -> None:
        self.pairs = pairs


_JSON_DECODER = json.JSONDecoder(object_pairs_hook=_JsonObj)


def _prepare_json_text(text: str) -> str:
    """Déséchappe les entités HTML et les guillemets JSON échappés."""
    unescaped = html_lib.unescape(text or "")
    if _ESCAPED_JSON_MARKER_RE.search(unescaped):
        unescaped = unescaped.replace(r"\"", '"').replace(r"\/", "/")
    return unescaped


def _is_truthy_flag(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return val != 0
    if isinstance(val, str):
        return val.strip().lower() in ("true", "1", "yes")
    return False


def _is_event_excluded(obj: Any) -> bool:
    """Inspecte récursivement un objet JSON d'événement pour exclure live/terminé."""
    if isinstance(obj, _JsonObj):
        for key, val in obj.pairs:
            k_low = key.lower()
            if k_low in _EXCLUDED_BOOL_KEYS and _is_truthy_flag(val):
                return True
            if (
                k_low in _EXCLUDED_STATUS_KEYS
                and isinstance(val, str)
                and val.strip().lower() in _EXCLUDED_STATUS_VALUES
            ):
                return True
            if _is_event_excluded(val):
                return True
    elif isinstance(obj, list):
        return any(_is_event_excluded(item) for item in obj)
    return False


def _collect_event_odds(obj: Any, target_keys: Tuple[str, ...]) -> List[str]:
    """Collecte les valeurs de cotes dans l'ordre du document au sein d'un objet JSON."""
    found: List[str] = []
    if isinstance(obj, _JsonObj):
        for key, val in obj.pairs:
            if key in target_keys:
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    found.append(str(val))
                elif isinstance(val, str) and re.fullmatch(r"\d+(?:\.\d+)?", val.strip()):
                    found.append(val.strip())
            else:
                found.extend(_collect_event_odds(val, target_keys))
    elif isinstance(obj, list):
        for item in obj:
            found.extend(_collect_event_odds(item, target_keys))
    return found


def _find_enclosing_brace_starts(text: str, pos: int, max_levels: int = 3) -> List[int]:
    """Remonte depuis pos jusqu'aux positions '{' englobantes (hors chaînes JSON)."""
    starts: List[int] = []
    depth = 0
    in_string = False
    idx = pos - 1
    while idx >= 0 and len(starts) < max_levels:
        ch = text[idx]
        if ch == '"':
            bs = 0
            j = idx - 1
            while j >= 0 and text[j] == "\\":
                bs += 1
                j -= 1
            if bs % 2 == 0:
                in_string = not in_string
        elif not in_string:
            if ch == "}":
                depth += 1
            elif ch == "{":
                if depth == 0:
                    starts.append(idx)
                else:
                    depth -= 1
        idx -= 1
    return starts


def _count_home_names(obj: Any) -> int:
    if isinstance(obj, _JsonObj):
        total = sum(1 for key, _ in obj.pairs if key == "home-name")
        return total + sum(_count_home_names(val) for _, val in obj.pairs)
    if isinstance(obj, list):
        return sum(_count_home_names(item) for item in obj)
    return 0


def _extract_home_away(obj: Any) -> Tuple[Optional[str], Optional[str]]:
    home: Optional[str] = None
    away: Optional[str] = None
    if isinstance(obj, _JsonObj):
        for key, val in obj.pairs:
            if key == "home-name" and isinstance(val, str) and home is None:
                home = val
            elif key == "away-name" and isinstance(val, str) and away is None:
                away = val
            elif home is None or away is None:
                sub_h, sub_a = _extract_home_away(val)
                home = home or sub_h
                away = away or sub_a
    elif isinstance(obj, list):
        for item in obj:
            sub_h, sub_a = _extract_home_away(item)
            home = home or sub_h
            away = away or sub_a
    return home, away


def _decode_event_objects(prepared: str) -> List[_JsonObj]:
    """Décode tous les objets JSON d'événement contenant 'home-name' (ordre libre)."""
    decoded_objects: List[_JsonObj] = []
    seen_spans: set[Tuple[int, int]] = set()

    for match in _HOME_NAME_KEY_RE.finditer(prepared):
        candidate_starts = _find_enclosing_brace_starts(prepared, match.start(), max_levels=3)
        chosen: Optional[Tuple[int, int, _JsonObj]] = None
        for start_idx in candidate_starts:
            try:
                obj, end_idx = _JSON_DECODER.raw_decode(prepared, start_idx)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, _JsonObj) or end_idx <= match.start():
                continue
            # Conserve le plus grand conteneur JSON qui correspond encore à UN seul événement
            if _count_home_names(obj) == 1:
                chosen = (start_idx, end_idx, obj)
            elif chosen is not None:
                break
        if chosen is not None:
            span = (chosen[0], chosen[1])
            if span not in seen_spans:
                seen_spans.add(span)
                decoded_objects.append(chosen[2])

    # Cas d'un fragment JSON valide sans accolades englobantes
    if not decoded_objects and _HOME_NAME_KEY_RE.search(prepared):
        wrapped = "{" + prepared.strip().strip(",") + "}"
        try:
            obj = _JSON_DECODER.decode(wrapped)
            if isinstance(obj, _JsonObj) and _count_home_names(obj) >= 1:
                decoded_objects.append(obj)
        except json.JSONDecodeError:
            pass

    return decoded_objects


def _extract_surname_and_initial(full_name: str) -> Tuple[str, str]:
    norm = normalize_text(full_name).replace("-", " ")
    parts = norm.split()
    if not parts:
        return "", ""
    if len(parts) == 1:
        return parts[0], ""
    return parts[-1], parts[0][0]


def _side_matches_player(side_text: str, full_name: str) -> bool:
    """Vérifie qu'un côté ('Home' ou 'Away') correspond au joueur par frontières de mots."""
    surname, first_init = _extract_surname_and_initial(full_name)
    if not surname:
        return False
    norm_side = normalize_text(side_text).replace("-", " ")
    if not re.search(rf"\b{re.escape(surname)}\b", norm_side):
        return False
    full_norm = normalize_text(full_name).replace("-", " ")
    if full_norm in norm_side:
        return True
    if first_init:
        side_tokens = [tok.rstrip(".") for tok in norm_side.split() if tok.rstrip(".") != surname]
        if side_tokens and not any(tok.startswith(first_init) for tok in side_tokens):
            return False
    return True


def _resolve_match_order(
    match_title: str, player_a_name: str, player_b_name: str
) -> Optional[bool]:
    """Retourne True si player_a est Home (gauche), False si player_a est Away, None sinon."""
    if not match_title or "/" in match_title:
        return None

    if " - " in match_title:
        left, right = match_title.split(" - ", 1)
        a_left = _side_matches_player(left, player_a_name)
        b_right = _side_matches_player(right, player_b_name)
        if a_left and b_right:
            return True
        a_right = _side_matches_player(right, player_a_name)
        b_left = _side_matches_player(left, player_b_name)
        if a_right and b_left:
            return False
        return None

    norm_title = normalize_text(match_title).replace("-", " ")
    sur_a, _ = _extract_surname_and_initial(player_a_name)
    sur_b, _ = _extract_surname_and_initial(player_b_name)
    if not sur_a or not sur_b or sur_a == sur_b:
        return None

    m_a = re.search(rf"\b{re.escape(sur_a)}\b", norm_title)
    m_b = re.search(rf"\b{re.escape(sur_b)}\b", norm_title)
    if not (m_a and m_b):
        return None
    return m_a.start() < m_b.start()


async def fetch_odds(
    session: aiohttp.ClientSession,
    player: str,
    timeout_seconds: float = ODDS_TIMEOUT_SECONDS,
) -> str:
    """Télécharge la page de recherche OddsPortal pour un joueur."""
    clean_query = normalize_text(player)
    if not clean_query:
        return ""
    encoded = quote(clean_query, safe="")
    url = f"https://www.oddsportal.com/search/{encoded}/tennis/"
    try:
        async with session.get(
            url, timeout=aiohttp.ClientTimeout(total=timeout_seconds)
        ) as resp:
            if resp.status == 200:
                return await resp.text()
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
        pass
    return ""


def _has_json_events(text: str) -> bool:
    prepared = _prepare_json_text(text)
    return bool(prepared and _HOME_NAME_KEY_RE.search(prepared))


def _extract_json_events(text: str) -> List[Tuple[str, str, str]]:
    """Extrait les événements (titre, cote1, cote2) pré-match via décodage JSON complet."""
    prepared = _prepare_json_text(text)
    events: List[Tuple[str, str, str]] = []

    for event_obj in _decode_event_objects(prepared):
        if _is_event_excluded(event_obj):
            continue
        home, away = _extract_home_away(event_obj)
        if not (home and away):
            continue
        title = f"{home} - {away}"
        if "/" in title:
            continue
        odds = _collect_event_odds(event_obj, ("maxOdds",))
        if len(odds) < 2:
            odds = _collect_event_odds(event_obj, ("avgOdds",))
        if len(odds) >= 2:
            events.append((title, odds[0], odds[1]))

    return events


def _extract_match_name(text: str) -> Optional[str]:
    prepared = _prepare_json_text(text)
    pat_name = r'"name"\s*:\s*"([A-Z][^{}"\\]*?\s*-\s*[^{}"\\]+?)"'
    match_name = re.search(pat_name, prepared)
    if match_name:
        return match_name.group(1)

    html_players = re.findall(r'<p class="order-[12][^"]*">([^<]+)</p>', text)
    return f"{html_players[0]} - {html_players[1]}" if len(html_players) >= 2 else None


def _extract_odds_values(text: str) -> Tuple[Optional[str], Optional[str]]:
    prepared = _prepare_json_text(text)
    odds = re.findall(r'"maxOdds"\s*:\s*"?([\d.]+)"?', prepared)
    if not odds:
        odds = re.findall(r'class="font-primary font-bold">([\d.]+)</p>', text)
    if not odds:
        odds = re.findall(r'"avgOdds"\s*:\s*"?([\d.]+)"?', prepared)
    return (odds[0], odds[1]) if len(odds) >= 2 else (None, None)


def extract_data(text: str) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Extrait l'intitulé du match simple à venir et les deux cotes (jamais live/terminé)."""
    if not text:
        return None, None, None
    if _has_json_events(text):
        events = _extract_json_events(text)
        return events[0] if events else (None, None, None)

    prepared = _prepare_json_text(text)
    if _FINISHED_TEXT_RE.search(prepared):
        return None, None, None
    name = _extract_match_name(text)
    if name and "/" in name:
        return None, None, None
    odds1, odds2 = _extract_odds_values(text)
    return name, odds1, odds2


def _html_contains_pair(html: str, player1_name: str, player2_name: str) -> bool:
    """Vérifie qu'un HTML OddsPortal contient bien le match pré-match exact entre les deux joueurs."""
    if not html:
        return False
    if _has_json_events(html):
        for title, odds1, odds2 in _extract_json_events(html):
            if odds1 and odds2 and _resolve_match_order(title, player1_name, player2_name) is not None:
                return True
        return False

    name, odds1, odds2 = extract_data(html)
    if name and odds1 and odds2:
        return _resolve_match_order(name, player1_name, player2_name) is not None
    return False


def _assign_player_odds(
    match_title: str, odds: Tuple[float, float], match: MatchAnalysisData
) -> bool:
    """Vérifie que c'est un simple (pas de '/') et que les DEUX joueurs correspondent."""
    a_is_first = _resolve_match_order(
        match_title, match.player_a.name, match.player_b.name
    )
    if a_is_first is None:
        return False

    if a_is_first:
        match.player_a.book_odds, match.player_b.book_odds = odds[0], odds[1]
    else:
        match.player_a.book_odds, match.player_b.book_odds = odds[1], odds[0]
    return True


def _update_odds_indices(match: MatchAnalysisData) -> None:
    odds_1, odds_2 = match.player_a.book_odds, match.player_b.book_odds
    if odds_1 < odds_2:
        match.confidence.book_fav_bonus = (20.0, 0.0)
    elif odds_1 > odds_2:
        match.confidence.book_fav_bonus = (0.0, 20.0)
    else:
        match.confidence.book_fav_bonus = (10.0, 10.0)


def process_odds(html: str, match: MatchAnalysisData) -> bool:
    """Parse et applique les cotes bookmakers au match si valides et non terminées."""
    if not html:
        return False

    if _has_json_events(html):
        for title, odds1, odds2 in _extract_json_events(html):
            if _assign_player_odds(title, (float(odds1), float(odds2)), match):
                _update_odds_indices(match)
                return True
        return False

    name, odds1, odds2 = extract_data(html)
    if not (name and odds1 and odds2):
        return False
    if not _assign_player_odds(name, (float(odds1), float(odds2)), match):
        return False
    _update_odds_indices(match)
    return True


async def fetch_both_odds(
    session: aiohttp.ClientSession, player1_name: str, player2_name: str
) -> Tuple[str, str]:
    """Tente le joueur 1 en priorité et court-circuite uniquement si la paire exacte est trouvée."""
    surname_1 = player1_name.split()[-1] if player1_name else ""
    surname_2 = player2_name.split()[-1] if player2_name else ""
    html1 = await fetch_odds(session, surname_1)
    if _html_contains_pair(html1, player1_name, player2_name):
        return html1, ""
    if normalize_text(surname_2) == normalize_text(surname_1):
        return html1, ""
    html2 = await fetch_odds(session, surname_2)
    return html1, html2


def apply_odds_data(html1: str, html2: str, match: MatchAnalysisData) -> MatchAnalysisData:
    """Applique les cotes bookmakers et met à jour le bonus favori modèle."""
    if not process_odds(html1, match):
        process_odds(html2, match)

    odds_a, odds_b = match.player_a.model_odds, match.player_b.model_odds
    if odds_a < odds_b:
        match.confidence.model_fav_bonus = (40.0, 0.0)
    elif odds_a > odds_b:
        match.confidence.model_fav_bonus = (0.0, 40.0)
    else:
        match.confidence.model_fav_bonus = (20.0, 20.0)
    return match


async def odds_match(
    match: MatchAnalysisData,
    session: Optional[aiohttp.ClientSession] = None,
    odds_future: Optional[asyncio.Future] = None,
) -> MatchAnalysisData:
    """Orchestre la récupération et l'application des cotes bookmakers."""
    if odds_future is not None:
        html1, html2 = await odds_future
        return apply_odds_data(html1, html2, match)

    if session is not None:
        html1, html2 = await fetch_both_odds(
            session, match.player_a.name, match.player_b.name
        )
        return apply_odds_data(html1, html2, match)

    async with aiohttp.ClientSession() as new_session:
        html1, html2 = await fetch_both_odds(
            new_session, match.player_a.name, match.player_b.name
        )
        return apply_odds_data(html1, html2, match)
