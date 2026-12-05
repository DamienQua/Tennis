"""Cached adapter for legacy backtest callers using a supplied Tennis Abstract table."""

from data_providers.elo_matcher import EloMatcher


class FastEloMatcher:
    def __init__(self, elo_text: str):
        self._records = EloMatcher.parse_table(elo_text)
        self.cache: dict[tuple[str, str], float] = {}

    def get_elo(self, player_archive_name: str, surface: str) -> float:
        key = (player_archive_name, surface)
        if key not in self.cache:
            rating = EloMatcher.rating_for_player(self._records, player_archive_name, surface)
            self.cache[key] = float(rating) if rating else 1500.0
        return self.cache[key]
