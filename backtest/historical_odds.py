"""Fournisseur de cotes historiques Tennis-Data.co.uk avec indexation O(1) et filtres stricts."""

import logging
import os
from typing import Any, Dict, List, Optional, Set, Tuple
import jaro
import pandas as pd
from utils.helpers import normalize_text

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
    "r16": "4th round",
    "4th round": "4th round",
    "r32": "3rd round",
    "3rd round": "3rd round",
    "r64": "2nd round",
    "2nd round": "2nd round",
    "r128": "1st round",
    "1st round": "1st round",
}


class HistoricalOddsProvider:
    """Charge et indexe les cotes de clôture et résultats historiques."""

    def __init__(self, data_dir: str = "backtest/data") -> None:
        self.data_dir = data_dir
        self._cache: Dict[str, pd.DataFrame] = {}
        self._surname_index: Dict[str, Dict[str, List[int]]] = {}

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
        self._cache[key] = data_frame
        self._build_surname_index(key, data_frame)
        return data_frame

    def _build_surname_index(self, key: str, data_frame: pd.DataFrame) -> None:
        index: Dict[str, List[int]] = {}
        for idx, row in data_frame.iterrows():
            for col in ("Winner_Clean", "Loser_Clean"):
                tokens = str(row[col]).replace(".", "").split()
                if tokens:
                    surname = tokens[0]
                    index.setdefault(surname, []).append(int(idx))
        self._surname_index[key] = index

    @staticmethod
    def _extract_surname_and_initial(raw_name: str) -> Tuple[str, str]:
        """Normalise 'Novak Djokovic' ou 'Djokovic N.' en (nom_famille, initiale)."""
        clean = normalize_text(raw_name).replace(".", "").replace("-", " ").strip()
        parts = clean.split()
        if not parts:
            return "", ""
        if len(parts) == 1:
            return parts[0], ""
        if len(parts[-1]) == 1:
            return " ".join(parts[:-1]), parts[-1]
        return parts[-1], parts[0][0]

    @classmethod
    def _name_matches(cls, player_full_name: str, candidate_name: str) -> bool:
        """Vérifie la correspondance exacte du nom de famille et de l'initiale."""
        p_surname, p_init = cls._extract_surname_and_initial(player_full_name)
        c_surname, c_init = cls._extract_surname_and_initial(candidate_name)
        if not p_surname or not c_surname:
            return False

        if p_surname == c_surname and (not p_init or not c_init or p_init == c_init):
            return True

        p_clean = normalize_text(player_full_name).replace("-", " ")
        c_clean = normalize_text(candidate_name).replace(".", "")
        return jaro.jaro_winkler_metric(p_clean, c_clean) >= 0.88

    def _candidate_row_indices(
        self, key: str, data_frame: pd.DataFrame, player_a: str, player_b: str
    ) -> List[int]:
        index = self._surname_index.get(key, {})
        sur_a, _ = self._extract_surname_and_initial(player_a)
        sur_b, _ = self._extract_surname_and_initial(player_b)
        candidates = set(index.get(sur_a, [])) | set(index.get(sur_b, []))
        if candidates:
            return sorted(candidates)
        return list(range(len(data_frame)))

    def _find_all_match_rows(
        self, key: str, data_frame: pd.DataFrame, player_a: str, player_b: str
    ) -> List[Tuple[pd.Series, bool]]:
        matches: List[Tuple[pd.Series, bool]] = []
        for idx in self._candidate_row_indices(key, data_frame, player_a, player_b):
            row = data_frame.iloc[idx]
            winner_name = str(row["Winner"])
            loser_name = str(row["Loser"])
            if self._name_matches(player_a, winner_name) and self._name_matches(player_b, loser_name):
                matches.append((row, True))
            elif self._name_matches(player_b, winner_name) and self._name_matches(player_a, loser_name):
                matches.append((row, False))
        return matches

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
        if q_norm == r_norm:
            return 1.0

        for syn_group in _TOURNAMENT_SYNONYMS:
            q_hit = any(alias in q_norm for alias in syn_group)
            r_hit = any(alias in r_norm for alias in syn_group)
            if q_hit and r_hit:
                return 0.95

        q_tokens = cls._meaningful_tokens(q_norm)
        r_tokens = cls._meaningful_tokens(r_norm)
        if q_tokens and r_tokens and (q_tokens & r_tokens):
            return 0.90

        if q_tokens and r_tokens:
            q_clean = " ".join(sorted(q_tokens))
            r_clean = " ".join(sorted(r_tokens))
            return float(jaro.jaro_winkler_metric(q_clean, r_clean))
        return float(jaro.jaro_winkler_metric(q_norm, r_norm))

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
                    and abs((pd.to_datetime(item[0].get("Date")) - target_dt).days) <= 3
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
                if cls._canonical_round(str(item[0].get("Round", ""))) == target_round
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
        """Retourne les cotes de clôture et le vainqueur réel, ou None si contexte incompatible."""
        key = f"{gender.lower()}_{year}"
        data_frame = self._load_dataset(year, gender)
        if data_frame.empty:
            return None

        matches = self._find_all_match_rows(key, data_frame, player_a, player_b)
        if not matches:
            return None

        found = self._disambiguate_matches(matches, tournament, match_date, round_name)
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
