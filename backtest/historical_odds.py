"""Fournisseur de cotes historiques Tennis-Data.co.uk avec indexation O(1) et filtres stricts."""

import logging
import os
import re
from typing import Any, Dict, List, Optional, Set, Tuple
import pandas as pd
from core.tournament_extractor import parse_tournament_heading
from utils.helpers import normalize_text
from utils.player_identity import resolve_name, surname_key

logger = logging.getLogger(__name__)

_TOURNAMENT_STOPWORDS: Set[str] = {
    "atp",
    "wta",
    "open",
    "cup",
    "tour",
    "championships",
    "championship",
    "international",
    "series",
    "masters",
    "slam",
    "tennis",
    "men",
    "women",
    "250",
    "500",
    "1000",
    "the",
}

_TOURNAMENT_SYNONYMS: Tuple[Set[str], ...] = (
    {"roland garros", "french open"},
    {"turin", "atp finals", "masters cup", "wtf", "nitto atp finals"},
    {"indian wells", "bnp paribas open"},
)

_ROUND_CANONICAL_MAP: Dict[str, str] = {
    "f": "final",
    "final": "final",
    "the final": "final",
    "sf": "semifinals",
    "semi": "semifinals",
    "semifinal": "semifinals",
    "semifinals": "semifinals",
    "qf": "quarterfinals",
    "quarter": "quarterfinals",
    "quarterfinal": "quarterfinals",
    "quarterfinals": "quarterfinals",
    "rr": "round robin",
    "round robin": "round robin",
}


class HistoricalOddsProvider:
    """Charge et indexe les cotes de clôture et résultats historiques."""

    def __init__(self, data_dir: str = "backtest/data") -> None:
        self.data_dir = data_dir
        self._cache: Dict[str, pd.DataFrame] = {}
        self._surname_index: Dict[str, Dict[str, List[int]]] = {}
        self._players_by_surname: Dict[str, Dict[str, Set[str]]] = {}

    def _load_dataset(self, year: int, gender: str) -> pd.DataFrame:
        key = f"{gender.lower()}_{year}"
        if key in self._cache:
            return self._cache[key]

        filepath = os.path.join(self.data_dir, f"{key}.xlsx")
        if not os.path.exists(filepath):
            return pd.DataFrame()

        data_frame = pd.read_excel(filepath)
        data_frame["Winner_Clean"] = data_frame["Winner"].astype(str).str.strip().str.lower()
        data_frame["Loser_Clean"] = data_frame["Loser"].astype(str).str.strip().str.lower()
        self._add_round_stages(data_frame)
        self._cache[key] = data_frame
        self._build_surname_index(key, data_frame)
        return data_frame

    @staticmethod
    def _add_round_stages(frame: pd.DataFrame) -> None:
        """Map numbered rounds only when eight advancing winners lead to the actual QFs."""
        if "Round" not in frame or "Tournament" not in frame:
            return
        frame["Round_stage"] = frame["Round"].astype(str).map(HistoricalOddsProvider._canonical_round)
        group_cols = [col for col in ("Tournament", "ATP", "WTA") if col in frame]
        for _, group in frame.groupby(group_cols):
            quarterfinals = group.loc[group.Round_stage == "quarterfinals"]
            quarterfinalists = set(quarterfinals.Winner) | set(quarterfinals.Loser)
            if len(quarterfinalists) != 8:
                continue
            numbered = group[group.Round_stage.str.fullmatch(r"[1-9](?:st|nd|rd|th) round")]
            rounds = list(numbered.groupby("Round_stage"))
            r16 = next((int(name[0]) for name, rows in rounds
                        if set(rows.Winner) == quarterfinalists), None)
            if r16 is not None:
                for name, rows in rounds:
                    distance = r16 - int(name[0])
                    if distance >= 0:
                        frame.loc[rows.index, "Round_stage"] = f"r{16 << distance}"

    def _build_surname_index(self, key: str, data_frame: pd.DataFrame) -> None:
        index: Dict[str, List[int]] = {}
        players: Dict[str, Set[str]] = {}
        for idx, row in data_frame.iterrows():
            for col in ("Winner_Clean", "Loser_Clean"):
                name = str(row[col])
                family = surname_key(name)
                index.setdefault(family, []).append(int(idx))
                players.setdefault(family, set()).add(name)
        self._surname_index[key] = index
        self._players_by_surname[key] = players

    def _find_all_match_rows(
        self, key: str, data_frame: pd.DataFrame, player_a: str, player_b: str
    ) -> List[Tuple[pd.Series, bool]]:
        directory = self._players_by_surname[key]
        a = resolve_name(player_a, directory.get(surname_key(player_a), ()))
        b = resolve_name(player_b, directory.get(surname_key(player_b), ()))
        if not a or not b or a == b:
            return []
        rows = data_frame.iloc[self._surname_index[key][surname_key(a)]]
        direct = (rows.Winner_Clean == a) & (rows.Loser_Clean == b)
        reverse = (rows.Winner_Clean == b) & (rows.Loser_Clean == a)
        return [(row, row.Winner_Clean == a)
                for _, row in rows.loc[direct | reverse].drop_duplicates().iterrows()]

    @staticmethod
    def _meaningful_tokens(text: str) -> Set[str]:
        norm = normalize_text(text).replace("-", " ")
        return {
            tok
            for tok in norm.split()
            if len(tok) >= 3 and not tok.isdigit() and tok not in _TOURNAMENT_STOPWORDS
        }

    @classmethod
    def _tournament_similarity(cls, query_tour: str, row_tour: str) -> float:
        q_norm = normalize_text(query_tour)
        r_norm = normalize_text(row_tour)
        if not q_norm or not r_norm:
            return 0.0
        # Event edition numbers distinguish Adelaide 1/2. Season and ATP/WTA
        # categories (250/500/1000) are not edition numbers.
        editions = r"\b\d{1,2}\b"
        if re.findall(editions, q_norm) != re.findall(editions, r_norm):
            return 0.0
        if q_norm == r_norm:
            return 1.0

        for syn_group in _TOURNAMENT_SYNONYMS:
            q_hit = any(alias in q_norm for alias in syn_group)
            r_hit = any(alias in r_norm for alias in syn_group)
            if q_hit and r_hit:
                return 0.95

        q_tokens = cls._meaningful_tokens(q_norm)
        r_tokens = cls._meaningful_tokens(r_norm)
        if q_tokens and r_tokens and (q_tokens <= r_tokens or r_tokens <= q_tokens):
            return 0.90
        return 0.0

    @staticmethod
    def _canonical_round(round_text: str) -> str:
        norm = normalize_text(round_text)
        return _ROUND_CANONICAL_MAP.get(norm, norm)

    @classmethod
    def _disambiguate_matches(
        cls,
        matches: List[Tuple[pd.Series, bool]],
        tournament: Optional[str],
        match_date: Optional[str],
        round_name: Optional[str],
    ) -> Optional[Tuple[pd.Series, bool]]:
        """Applique strictement tous les filtres fournis, même sur un candidat unique."""
        filtered = list(matches)

        if match_date:
            try:
                target_dt = pd.to_datetime(match_date)
                filtered = [
                    item
                    for item in filtered
                    if pd.notna(item[0].get("Date"))
                    and pd.to_datetime(item[0].get("Date")).date() == target_dt.date()
                ]
            except (ValueError, TypeError):
                return None
            if not filtered:
                return None

        if tournament:
            scored = [
                (cls._tournament_similarity(tournament, str(item[0].get("Tournament", ""))), item)
                for item in filtered
            ]
            valid = [(score, item) for score, item in scored if score >= 0.75]
            if not valid:
                return None
            best_score = max(score for score, _ in valid)
            filtered = [item for score, item in valid if score >= best_score - 0.05]

        if round_name:
            target_round = cls._canonical_round(round_name)
            filtered = [
                item
                for item in filtered
                if target_round in (
                    cls._canonical_round(str(item[0].get("Round", ""))),
                    item[0].get("Round_stage"),
                )
            ]
            if not filtered:
                return None

        if len(filtered) == 1:
            return filtered[0]

        logger.warning(
            "Confrontation historique ambiguë (%d matchs correspondants pour tournament=%r, date=%r).",
            len(filtered),
            tournament,
            match_date,
        )
        return None

    def find_match_row(
        self,
        player_a: str,
        player_b: str,
        year: int,
        gender: str = "atp",
        tournament: Optional[str] = None,
        match_date: Optional[str] = None,
        round_name: Optional[str] = None,
    ) -> Optional[Tuple[pd.Series, bool]]:
        """Retourne les cotes de clôture et le vainqueur réel, ou None si contexte incompatible."""
        key = f"{gender.lower()}_{year}"
        data_frame = self._load_dataset(year, gender)
        if data_frame.empty:
            return None

        matches = self._find_all_match_rows(key, data_frame, player_a, player_b)
        if not matches:
            return None

        # Le tournoi de fin de saison 2026 a eu lieu à Indian Wells. Ce nom
        # désigne cette édition, pas l'Open de mars dans la même ville.
        heading = parse_tournament_heading(tournament) if tournament else None
        title = heading[0] if heading else tournament
        if (year, gender.lower()) == (2026, "wta") and normalize_text(title or "") in {
            "indian wells wta champs", "2026 indian wells wta champs",
        }:
            tournament = "WTA Finals"
            matches = [
                item for item in matches
                if normalize_text(str(item[0]["Tournament"])) == "wta finals"
            ]
        return self._disambiguate_matches(matches, tournament, match_date, round_name)

    def get_match_odds(
        self,
        player_a: str,
        player_b: str,
        year: int,
        gender: str = "atp",
        tournament: Optional[str] = None,
        match_date: Optional[str] = None,
        round_name: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Retourne les cotes de clôture et le vainqueur réel du match."""
        found = self.find_match_row(player_a, player_b, year, gender, tournament, match_date, round_name)
        if not found:
            return None

        row, a_is_winner = found
        return self._format_odds_dict(row, player_a, player_b, a_is_winner)

    @staticmethod
    def _extract_market_odds(row: pd.Series, prefix: str) -> Tuple[float, float]:
        win_odd = float(row.get(f"{prefix}W", 0.0) or 0.0)
        loss_odd = float(row.get(f"{prefix}L", 0.0) or 0.0)
        return win_odd, loss_odd

    @classmethod
    def _format_odds_dict(
        cls, row: pd.Series, player_a: str, player_b: str, a_is_winner: bool
    ) -> Dict[str, Any]:
        odds_w: Dict[str, float] = {}
        odds_l: Dict[str, float] = {}
        for book in ("B365", "PS", "Avg"):
            win_odd, loss_odd = cls._extract_market_odds(row, book)
            k_name = book.lower()
            odds_w[k_name] = win_odd
            odds_l[k_name] = loss_odd

        return {
            "winner": player_a if a_is_winner else player_b,
            "loser": player_b if a_is_winner else player_a,
            "a_is_winner": a_is_winner,
            "tournament": str(row.get("Tournament", "")),
            "date": str(row.get("Date", "")),
            "odds_a": odds_w if a_is_winner else odds_l,
            "odds_b": odds_l if a_is_winner else odds_w,
        }
