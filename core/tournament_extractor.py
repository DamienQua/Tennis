"""Extraction des métadonnées du tournoi, de la surface, des classements et du statut."""

from datetime import datetime, timezone
import re
from collections.abc import Mapping, Sequence
from typing import Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlsplit
from bs4 import BeautifulSoup
from utils.helpers import parse_english_date

TournamentCatalog = Mapping[str, str] | Sequence[str]
_SITE = "https://tennisinsight.com"
_SURFACE_SUFFIX = re.compile(
    r"\s+-\s+(?P<surface>(?:Indoor\s+|Outdoor\s+)?(?:Hard|Clay|Grass|Carpet))(?:\s+Court)?\s*$",
    re.IGNORECASE,
)


def tournament_link(href: str) -> str:
    """URL canonique d'une fiche tournoi du fournisseur, ou chaîne vide."""
    url = urlsplit(urljoin(_SITE, href))
    path = url.path.rstrip("/")
    if url.netloc != "tennisinsight.com" or not re.fullmatch(r"/tournament/\d+/[\w-]+", path):
        return ""
    return _SITE + path


def parse_tournament_heading(text: str) -> Optional[Tuple[str, str]]:
    match = _SURFACE_SUFFIX.search(text.strip())
    if not match:
        return None
    name = text.strip()[:match.start()].split(" (")[0].strip()
    return (name, match["surface"].title().removeprefix("Outdoor ")) if name else None

_SIGNED_NUM_RE = re.compile(r"([+\-]?\d+(?:\.\d+)?)")
_FINISHED_RE = re.compile(r"\b(?:def\.(?=\s|$)|defeated\b)", re.IGNORECASE)
_SCORE_RE = re.compile(r"(?:\b\d{1,2}-\d{1,2}\b|\bw/o\b|\bwalkover\b|\bret\.)", re.IGNORECASE)
_LIVE_MARKERS = ("in progress", "live now", "live score")
_ISO_UTC_RE = re.compile(
    r"\b(\d{4}-\d{2}-\d{2})[T\s](\d{2}:\d{2})(?::\d{2})?\s*(?:Z|UTC|GMT)\b",
    re.IGNORECASE,
)
_EN_DATETIME_RE = re.compile(
    r"\b([A-Za-z]{3,9}\.?\s+\d{1,2},?\s+\d{4})\s*(?:at\s+|,\s*|\s+)(\d{1,2}:\d{2})\s*(?:GMT|UTC)\b",
    re.IGNORECASE,
)
_DMY_DATETIME_RE = re.compile(
    r"\b(\d{1,2}\s+[A-Za-z]{3,9}\.?\s+\d{4})\s*(?:at\s+|,\s*|\s+)(\d{1,2}:\d{2})\s*(?:GMT|UTC)\b",
    re.IGNORECASE,
)
_TIME_GMT_RE = re.compile(r"\b(\d{1,2}):(\d{2})\s*(?:GMT|UTC)\b", re.IGNORECASE)


def _normalize_minus(text: str) -> str:
    return (text or "").replace("\u2212", "-").replace("\u2013", "-").replace("\u2014", "-")


def _extract_signed_float(text: str) -> Optional[float]:
    cleaned = _normalize_minus(text).replace(",", ".")
    match = _SIGNED_NUM_RE.search(cleaned)
    if not match:
        return None
    try:
        return float(match.group(1))
    except ValueError:
        return None


def _read_bio_pair(data: BeautifulSoup, selectors: tuple[str, str]) -> tuple[str, str]:
    elements = [data.select_one(selector) for selector in selectors]
    return tuple(el.get_text(" ", strip=True) if el else "" for el in elements)


def _decimal_pair_favorite(a: float, b: float) -> List[int]:
    if not (a > 1 and b > 1):
        return [0, 0]
    return [int(a < b), int(b < a)]


def _strip_noise_blocks(soup: BeautifulSoup) -> BeautifulSoup:
    """Retourne un clone nettoyé des blocs H2H, navigation et sidebars (autres matchs)."""
    clone = BeautifulSoup(str(soup), "lxml")
    for tag in clone.find_all(["nav", "aside", "script", "style"]):
        tag.decompose()
    for blk in clone.find_all(class_="h2h-matches"):
        blk.decompose()
    for blk in clone.find_all(
        class_=lambda c: bool(c) and "sidebar" in " ".join(c if isinstance(c, list) else [c]).lower()
    ):
        blk.decompose()
    return clone


def extract_match_status_blocks(
    soup: Optional[BeautifulSoup],
) -> Dict[str, List[str]]:
    """Extrait les textes dédiés (match-time, match-score, en-tête match) sans le bruit latéral."""
    blocks: Dict[str, List[str]] = {
        "time": [],
        "score": [],
        "header": [],
    }
    if not soup:
        return blocks

    clone = _strip_noise_blocks(soup)

    # Un commentaire ou une rencontre voisine dans le parent n'est pas un résultat.
    selectors = {
        "time": ".match-time",
        "score": ".match-score",
        "header": ".match-preview-header, .match-header, .match-result, .match-summary, .result-banner",
    }
    for key, selector in selectors.items():
        blocks[key] = [node.get_text(" ", strip=True) for node in clone.select(selector)]
    return blocks


def _parse_scheduled_utc(text: str, now_utc: datetime) -> Optional[datetime]:
    """Extrait l'horaire programmé UTC/GMT depuis le bloc horaire TennisInsight."""
    iso_m = _ISO_UTC_RE.search(text)
    if iso_m:
        try:
            dt = datetime.strptime(f"{iso_m.group(1)} {iso_m.group(2)}", "%Y-%m-%d %H:%M")
            return dt.replace(tzinfo=timezone.utc)
        except ValueError:
            pass

    en_m = _EN_DATETIME_RE.search(text)
    if en_m:
        try:
            base = parse_english_date(en_m.group(1))
            hour, minute = [int(x) for x in en_m.group(2).split(":")]
            return base.replace(hour=hour, minute=minute, tzinfo=timezone.utc)
        except ValueError:
            pass

    dmy_m = _DMY_DATETIME_RE.search(text)
    if dmy_m:
        parts = dmy_m.group(1).split()
        if len(parts) == 3:
            try:
                base = parse_english_date(f"{parts[1]} {parts[0]} {parts[2]}")
                hour, minute = [int(x) for x in dmy_m.group(2).split(":")]
                return base.replace(hour=hour, minute=minute, tzinfo=timezone.utc)
            except ValueError:
                pass

    time_m = _TIME_GMT_RE.search(text)
    if time_m:
        hour, minute = int(time_m.group(1)), int(time_m.group(2))
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return now_utc.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return None


class TournamentExtractor:
    """Extrait le tournoi, la surface, le classement mondial, le favori et le statut."""

    @staticmethod
    def extract_tournament_slug(match_url: str) -> str:
        """Extrait le slug du tournoi depuis l'URL du match."""
        found = re.search(r"/\d{4}-([^/]+)/", match_url)
        if found:
            return found.group(1)
        parts = [part for part in match_url.split("/") if part]
        return parts[-2] if len(parts) >= 2 else match_url

    @classmethod
    def determine_tournament_and_surface(
        cls, match_url: str, tournaments: TournamentCatalog
    ) -> Tuple[str, str]:
        """Détermine le nom du tournoi et la surface."""
        slug = cls.extract_tournament_slug(match_url)
        # Compatibilité avec les anciens appelants passant une liste de titres.
        # Ne jamais substituer le tournoi le plus ressemblant ni inventer du dur.
        key = re.split(r"-(?:atp|wta)(?:-\d+)?$", slug.lower())[0]
        titles = tournaments.values() if isinstance(tournaments, Mapping) else tournaments
        candidates = set()
        for title in titles:
            metadata = parse_tournament_heading(title)
            if metadata and re.sub(r"\W+", "-", metadata[0].lower()).strip("-") in {key, slug}:
                candidates.add(metadata)
        if len(candidates) == 1:
            return candidates.pop()
        return slug.replace("-", " ").title(), ""

    @staticmethod
    def parse_player_rankings(data: BeautifulSoup) -> List[int]:
        """Extrait les classements ATP/WTA des deux joueurs."""
        rankings: List[int] = []
        clean_txt = data.text.replace("Unknown", "1000")
        for idx in range(2):
            try:
                ranking = int(clean_txt.split("(HI")[idx].split("\n")[-1].strip())
            except (ValueError, IndexError, AttributeError):
                ranking = 1000
            rankings.append(ranking)
        return rankings

    @staticmethod
    def who_is_favorite(
        data: Optional[BeautifulSoup],
        book_odds: Optional[Tuple[float, float]] = None,
    ) -> List[int]:
        """Identifie le favori via cotes moneyline validées, sinon depuis mp_bio (handicap/cote)."""
        if book_odds and min(book_odds) > 1:
            return _decimal_pair_favorite(*book_odds)
        if data is None:
            return [0, 0]
        moneyline = _read_bio_pair(data, (".mp_bio_left .odds-playerA", ".mp_bio_right .odds-playerB"))
        a, b = (_extract_signed_float(txt) or 0 for txt in moneyline)
        if min(a, b) > 1:
            return _decimal_pair_favorite(a, b)
        left, right = _read_bio_pair(data, (".mp_bio_left li:last-child", ".mp_bio_right li:last-child"))
        a, b = _extract_signed_float(left), _extract_signed_float(right)
        if a is None or b is None:
            return [0, 0]
        if "%" in left and "%" in right:
            return [int(a > b), int(b > a)]
        return [int(a < b), int(b < a)]

    @staticmethod
    def check_match_prematch_status(
        soup_main: Optional[BeautifulSoup],
        soup_overview: Optional[BeautifulSoup],
        now_utc: Optional[datetime] = None,
    ) -> Tuple[bool, str]:
        """Distingue avant-match, commencé/terminé et statut inconnu (refusé par défaut)."""
        current_utc = now_utc or datetime.now(timezone.utc)
        all_times: List[str] = []
        all_scores: List[str] = []
        all_headers: List[str] = []

        for soup in (soup_main, soup_overview):
            blocks = extract_match_status_blocks(soup)
            all_times.extend(blocks["time"])
            all_scores.extend(blocks["score"])
            all_headers.extend(blocks["header"])

        if any(marker in txt.lower() for txt in (*all_times, *all_scores, *all_headers)
               for marker in _LIVE_MARKERS):
            return False, "match_live"
        # Un score sans marqueur live bloque aussi les analyses avant-match.
        for score_txt in all_scores:
            if _SCORE_RE.search(score_txt):
                return False, "match_finished"

        # 2. Résultat explicite 'def.' / 'defeated' dans l'en-tête match
        for txt in (*all_headers, *all_times):
            if _FINISHED_RE.search(txt):
                return False, "match_finished"

        # 4. Horaire programmé (.match-time prioritaire, puis en-tête match)
        for txt in (*all_times, *all_headers):
            scheduled = _parse_scheduled_utc(txt, current_utc)
            if scheduled is not None:
                if current_utc >= scheduled:
                    return False, f"match_started ({scheduled.strftime('%Y-%m-%d %H:%M UTC')})"
                return True, "prematch"

        # 5. Aucun horaire ni statut identifiable -> refuser le statut inconnu
        return False, "status_unknown"


extract_tournament_slug = TournamentExtractor.extract_tournament_slug
determine_tournament_and_surface = TournamentExtractor.determine_tournament_and_surface
parse_player_rankings = TournamentExtractor.parse_player_rankings
who_is_favorite = TournamentExtractor.who_is_favorite
check_match_prematch_status = TournamentExtractor.check_match_prematch_status
