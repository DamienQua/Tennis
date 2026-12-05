"""Conservative name resolution for TennisInsight, Tennis Abstract and Tennis-Data."""

from collections.abc import Iterable
from functools import lru_cache

from utils.helpers import normalize_text


_ALIASES = {"cori gauff": "coco gauff", "xin yu wang": "xinyu wang"}


@lru_cache(maxsize=16384)
def _tokens(name: str) -> tuple[str, ...]:
    text = normalize_text(name).replace("-", " ").replace("’", "'")
    return tuple(_ALIASES.get(text, text).split())


def _abbreviated(token: str) -> bool:
    return token.endswith(".") or len(token) == 1


@lru_cache(maxsize=16384)
def _abbreviation(tokens: tuple[str, ...]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Split De Minaur A., Cerundolo J.M., J. M. Cerundolo, or Wang Xin."""
    if len(tokens) < 2:
        return (), ()
    if _abbreviated(tokens[-1]):
        index = len(tokens) - 1
        while index > 1 and _abbreviated(tokens[index - 1]):
            index -= 1
        family, given = tokens[:index], tokens[index:]
    elif _abbreviated(tokens[0]):
        index = 1
        while index < len(tokens) - 1 and _abbreviated(tokens[index]):
            index += 1
        family, given = tokens[index:], tokens[:index]
    else:
        return (), ()
    prefixes = tuple(part for token in given for part in token.split(".") if part)
    return family, prefixes


def surname_key(name: str) -> str:
    """Last surname token, only for collecting possible candidates."""
    tokens = _tokens(name)
    family, _ = _abbreviation(tokens)
    return (family or tokens or ("",))[-1]


def _matches_full(full: tuple[str, ...], family: tuple[str, ...], given: tuple[str, ...]) -> bool:
    if len(full) <= len(family) or full[-len(family):] != family:
        return False
    names = full[:-len(family)]
    return len(given) <= len(names) and all(n.startswith(g) for n, g in zip(names, given))


def names_match(left: str, right: str, *, allow_surname: bool = False) -> bool:
    """Never collapse distinct full names. Accept a prefix only if explicitly abbreviated."""
    a, b = _tokens(left), _tokens(right)
    if not a or not b:
        return False
    if a == b:
        return True
    if len(a) == 1 or len(b) == 1:
        return allow_surname and surname_key(left) == surname_key(right)
    af, ag = _abbreviation(a)
    bf, bg = _abbreviation(b)
    if af and bf:
        return af == bf and ag == bg
    if af:
        return _matches_full(b, af, ag)
    if bf:
        return _matches_full(a, bf, bg)
    return False


def resolve_name(query: str, candidates: Iterable[str], *, allow_surname: bool = False) -> str | None:
    """Return a unique compatible source key; ambiguity or contradiction means no match."""
    matches = {c for c in candidates if names_match(query, c, allow_surname=allow_surname)}
    return next(iter(matches)) if len(matches) == 1 else None
