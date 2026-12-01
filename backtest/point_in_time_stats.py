"""Calculateur chronologiquement pur (zéro look-ahead bias) des stats, H2H et ELO."""

from bisect import bisect_left
from datetime import timedelta
from typing import Dict, List, Set, Tuple
import pandas as pd
from core.models import H2HMetrics
from core.player_extractor import PlayerExtractor
from utils.helpers import normalize_surface, normalize_text

INITIAL_ELO = 1500.0
ELO_K_FACTOR = 32.0


def _expected_score(rating_a: float, rating_b: float) -> float:
    return 1.0 / (1.0 + 10.0 ** ((rating_b - rating_a) / 400.0))


def _pct(wins: int, total: int, default: float = 50.0) -> float:
    return round((wins / total) * 100.0, 2) if total > 0 else default


def _parse_archive_identity(raw_key: str) -> Tuple[str, str]:
    """Extrait (surname_norm, given_abbrev) depuis un nom d'archive Tennis-Data ou complet."""
    norm = normalize_text(raw_key).replace("-", " ")
    tokens = norm.split()
    if not tokens:
        return "", ""
    if len(tokens) == 1:
        return tokens[0].strip("."), ""

    # Format Tennis-Data : "zverev a.", "pliskova ka.", "cerundolo j.m.", "de minaur a."
    if "." in tokens[-1] or len(tokens[-1]) == 1:
        idx = len(tokens) - 1
        while idx > 0 and ("." in tokens[idx - 1] or len(tokens[idx - 1]) == 1):
            idx -= 1
        surname = " ".join(tok.strip(".") for tok in tokens[:idx])
        given_abbrev = "".join(tok.replace(".", "") for tok in tokens[idx:])
        return surname.strip(), given_abbrev.strip()

    # Format nom complet : "alexander zverev", "juan manuel cerundolo"
    surname = tokens[-1].strip(".")
    given = tokens[0].strip(".")
    return surname, given[:1]


class PointInTimeStats:
    """Maintient l'historique, le H2H et l'ELO glissant par surface avant chaque match."""

    def __init__(self, matches_df: pd.DataFrame) -> None:
        self.player_history: Dict[str, List[Tuple[pd.Timestamp, str, bool, str]]] = {}
        self.player_dates: Dict[str, List[pd.Timestamp]] = {}
        self.elo_history: Dict[str, Dict[str, List[Tuple[pd.Timestamp, float, float]]]] = {}
        self.elo_dates: Dict[str, Dict[str, List[pd.Timestamp]]] = {}
        self._id_by_sur_abbrev: Dict[Tuple[str, str], Set[str]] = {}
        self._id_by_sur_init: Dict[Tuple[str, str], Set[str]] = {}
        self._build_index(matches_df)

    def _record_elo_snapshot(
        self,
        player: str,
        surf: str,
        match_date: pd.Timestamp,
        elo_before: float,
        elo_after: float,
    ) -> None:
        self.elo_history.setdefault(player, {}).setdefault(surf, []).append(
            (match_date, elo_before, elo_after)
        )
        self.elo_dates.setdefault(player, {}).setdefault(surf, []).append(match_date)

    def _index_player_identity(self, player_key: str) -> None:
        surname, given_abbrev = _parse_archive_identity(player_key)
        if not surname or not given_abbrev:
            return
        self._id_by_sur_abbrev.setdefault((surname, given_abbrev), set()).add(player_key)
        self._id_by_sur_init.setdefault((surname, given_abbrev[0]), set()).add(player_key)
        sur_parts = surname.split()
        if len(sur_parts) > 1:
            self._id_by_sur_abbrev.setdefault((sur_parts[-1], given_abbrev), set()).add(player_key)
            self._id_by_sur_init.setdefault((sur_parts[-1], given_abbrev[0]), set()).add(player_key)

    def _build_index(self, matches_df: pd.DataFrame) -> None:
        if matches_df.empty:
            return
        df_sorted = matches_df.copy()
        df_sorted["Date"] = pd.to_datetime(df_sorted["Date"])
        df_sorted = df_sorted.sort_values("Date").reset_index(drop=True)

        current_elo: Dict[Tuple[str, str], float] = {}

        for _, row in df_sorted.iterrows():
            match_date = row["Date"]
            surf_key = normalize_surface(str(row.get("Surface", "")))
            winner = str(row.get("Winner", "")).strip().lower()
            loser = str(row.get("Loser", "")).strip().lower()

            if winner:
                self.player_history.setdefault(winner, []).append(
                    (match_date, surf_key, True, loser)
                )
            if loser:
                self.player_history.setdefault(loser, []).append(
                    (match_date, surf_key, False, winner)
                )

            if winner and loser:
                elo_w = current_elo.get((winner, surf_key), INITIAL_ELO)
                elo_l = current_elo.get((loser, surf_key), INITIAL_ELO)
                exp_w = _expected_score(elo_w, elo_l)
                new_elo_w = round(elo_w + ELO_K_FACTOR * (1.0 - exp_w), 1)
                new_elo_l = round(elo_l + ELO_K_FACTOR * (0.0 - (1.0 - exp_w)), 1)

                self._record_elo_snapshot(winner, surf_key, match_date, elo_w, new_elo_w)
                self._record_elo_snapshot(loser, surf_key, match_date, elo_l, new_elo_l)
                current_elo[(winner, surf_key)] = new_elo_w
                current_elo[(loser, surf_key)] = new_elo_l

        for player, entries in self.player_history.items():
            self.player_dates[player] = [item[0] for item in entries]
            self._index_player_identity(player)

    def resolve_player_key(self, player_name: str) -> str:
        """Résout un nom complet TennisInsight ou abrégé vers la clé canonique de l'archive."""
        raw = (player_name or "").strip()
        if not raw:
            return ""
        direct = raw.lower()
        if direct in self.player_history:
            return direct

        alias = PlayerExtractor.PLAYER_ALIASES.get(raw, raw)
        alias_low = alias.strip().lower()
        if alias_low in self.player_history:
            return alias_low

        norm = normalize_text(alias).replace("-", " ")
        tokens = [tok.strip(".") for tok in norm.split() if tok.strip(".")]
        if len(tokens) < 2:
            return ""

        # Construit les variantes (patronyme, codes prénom) pour désambiguïser (ex: Pliskova Ka/Kr, Cerundolo J.M.)
        surname_candidates = [tokens[-1]]
        if len(tokens) >= 3:
            surname_candidates.insert(0, " ".join(tokens[1:]))
        first_name = tokens[0]
        all_initials = "".join(tok[0] for tok in tokens[:-1])
        abbrev_candidates = []
        for code in (all_initials, first_name[:2], first_name[:1]):
            if code and code not in abbrev_candidates:
                abbrev_candidates.append(code)

        for sur in surname_candidates:
            for abbr in abbrev_candidates:
                hits = self._id_by_sur_abbrev.get((sur, abbr), set())
                if len(hits) == 1:
                    return next(iter(hits))

        for sur in surname_candidates:
            hits = self._id_by_sur_init.get((sur, first_name[0]), set())
            if len(hits) == 1:
                return next(iter(hits))

        return ""

    def get_player_elo_before(
        self, player_name: str, match_date: pd.Timestamp, surface: str
    ) -> float:
        """Retourne l'ELO du joueur sur la surface strictement avant match_date."""
        p_clean = self.resolve_player_key(player_name)
        if not p_clean:
            return INITIAL_ELO
        surf_key = normalize_surface(surface)
        dates = self.elo_dates.get(p_clean, {}).get(surf_key, [])
        if not dates:
            return INITIAL_ELO

        idx = bisect_left(dates, match_date)
        snapshots = self.elo_history[p_clean][surf_key]
        if idx < len(snapshots) and snapshots[idx][0] == match_date:
            return snapshots[idx][1]
        if idx > 0:
            return snapshots[idx - 1][2]
        return INITIAL_ELO

    def get_player_profile_before(
        self, player_name: str, match_date: pd.Timestamp, surface: str
    ) -> Dict[str, float]:
        """Calcule l'ensemble des fenêtres de forme et volume strictement avant match_date."""
        defaults = {
            "win_pct_last_10": 50.0,
            "win_pct_last_50": 50.0,
            "win_pct_1y": 50.0,
            "win_pct_career": 50.0,
            "win_pct_1y_surface": 50.0,
            "win_pct_career_surface": 50.0,
            "matches_last_month": 0,
            "matches_1y": 0,
        }
        p_clean = self.resolve_player_key(player_name)
        history = self.player_history.get(p_clean, [])
        if not history:
            return defaults

        end_idx = bisect_left(self.player_dates[p_clean], match_date)
        if end_idx == 0:
            return defaults

        prior = history[:end_idx]
        surf_key = normalize_surface(surface)
        date_12m = match_date - timedelta(days=365)
        date_30d = match_date - timedelta(days=30)

        last_10 = prior[-10:]
        last_50 = prior[-50:]
        w_career = sum(1 for item in prior if item[2])
        w_12m = tot_12m = 0
        w_surf = tot_surf = 0
        w_12m_surf = tot_12m_surf = 0
        matches_30d = 0

        for m_date, m_surf, is_win, _ in prior:
            if m_date >= date_30d:
                matches_30d += 1
            if m_date >= date_12m:
                tot_12m += 1
                w_12m += int(is_win)
                if m_surf == surf_key:
                    tot_12m_surf += 1
                    w_12m_surf += int(is_win)
            if m_surf == surf_key:
                tot_surf += 1
                w_surf += int(is_win)

        return {
            "win_pct_last_10": _pct(sum(1 for item in last_10 if item[2]), len(last_10)),
            "win_pct_last_50": _pct(sum(1 for item in last_50 if item[2]), len(last_50)),
            "win_pct_1y": _pct(w_12m, tot_12m),
            "win_pct_career": _pct(w_career, len(prior)),
            "win_pct_1y_surface": _pct(w_12m_surf, tot_12m_surf),
            "win_pct_career_surface": _pct(w_surf, tot_surf),
            "matches_last_month": matches_30d,
            "matches_1y": tot_12m,
        }

    def get_player_stats_before(
        self, player_name: str, match_date: pd.Timestamp, surface: str
    ) -> Tuple[float, float, int]:
        """Calcule (% victoires 12 mois, % surface, nb matchs 12 mois) avant match_date."""
        profile = self.get_player_profile_before(player_name, match_date, surface)
        return (
            float(profile["win_pct_1y"]),
            float(profile["win_pct_career_surface"]),
            int(profile["matches_1y"]),
        )

    def get_h2h_before(
        self, player_a: str, player_b: str, match_date: pd.Timestamp, surface: str
    ) -> H2HMetrics:
        """Calcule les ratios H2H strictement avant match_date."""
        pa = self.resolve_player_key(player_a)
        pb = self.resolve_player_key(player_b)
        history = self.player_history.get(pa, [])
        if not history or not pb:
            return H2HMetrics()

        end_idx = bisect_left(self.player_dates[pa], match_date)
        if end_idx == 0:
            return H2HMetrics()

        surf_key = normalize_surface(surface)
        date_12m = match_date - timedelta(days=365)
        w_all = l_all = w_1y = l_1y = w_surf = l_surf = 0

        for m_date, m_surf, is_win, opp in history[:end_idx]:
            if opp != pb:
                continue
            if is_win:
                w_all += 1
                if m_date >= date_12m:
                    w_1y += 1
                if m_surf == surf_key:
                    w_surf += 1
            else:
                l_all += 1
                if m_date >= date_12m:
                    l_1y += 1
                if m_surf == surf_key:
                    l_surf += 1

        def _pair(wa: int, wb: int) -> Tuple[float, float]:
            tot = wa + wb
            return (
                (0.0, 0.0)
                if tot == 0
                else (round(100.0 * wa / tot, 2), round(100.0 * wb / tot, 2))
            )

        return H2HMetrics(
            all_time=_pair(w_all, l_all),
            last_year=_pair(w_1y, l_1y),
            surface=_pair(w_surf, l_surf),
            games=(0.0, 0.0),
        )
