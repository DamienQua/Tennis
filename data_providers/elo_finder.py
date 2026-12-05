"""Récupération asynchrone des classements ELO avec cache disque TTL."""

import asyncio
import logging
import math
import os
from tempfile import NamedTemporaryFile
import time
from typing import Optional
import aiohttp
import requests
from bs4 import BeautifulSoup

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_TRANSIENT_HTTP = {429, 500, 502, 503, 504}
ELO_CACHE_TTL_SECONDS = 12 * 3600  # 12 heures
ELO_MAX_FALLBACK_AGE = 14 * 24 * 3600  # deux cycles de publication hebdomadaires
logger = logging.getLogger(__name__)


class EloUnavailable(RuntimeError):
    """Source Tennis Abstract temporairement inaccessible."""


class EloAccessDenied(RuntimeError):
    """Accès refusé par Tennis Abstract, sans cache de secours utilisable."""


class EloFetcher:
    @staticmethod
    def _download(url: str, user_agent: str) -> str:
        headers = {"User-Agent": user_agent, "Accept-Language": "en-US,en;q=0.9"}
        with requests.get(url, headers=headers, timeout=20) as response:
            response.raise_for_status()
            response.encoding = response.apparent_encoding or "utf-8"
            return response.text

    @staticmethod
    async def fetch_data(
        url: str,
        user_agent: str = DEFAULT_USER_AGENT,
        session: Optional[aiohttp.ClientSession] = None,
    ) -> str:
        """Transport propre à Tennis Abstract ; session aiohttp acceptée pour compatibilité."""
        for attempt in range(3):
            try:
                # requests est synchrone ; la boucle du pipeline reste disponible.
                return await asyncio.to_thread(EloFetcher._download, url, user_agent)
            except requests.HTTPError as err:
                if err.response is None or err.response.status_code not in _TRANSIENT_HTTP:
                    raise
            except requests.exceptions.SSLError:
                raise
            except (requests.Timeout, requests.ConnectionError):
                pass
            if attempt < 2:
                await asyncio.sleep(attempt + 1)
        raise EloUnavailable(f"Tennis Abstract indisponible après trois tentatives : {url}")


def _valid_elo_row(line: str) -> bool:
    parts = line.rsplit(None, 3)
    if len(parts) != 4:
        return False
    try:
        ratings = [float(v) for v in parts[1:] if v.lower() not in {"-", "—", "n/a", "na"}]
    except ValueError:
        return False
    return bool(ratings) and all(math.isfinite(v) and v > 0 for v in ratings)


def _parse_elo_table(content: str, circuit: str) -> str:
    """Extrait par en-tête les cotes dur, terre et gazon dans l'ordre attendu du cache."""
    required = ("player", "helo", "celo", "gelo")
    soup = BeautifulSoup(content, "lxml")
    for cell in soup.select("tr > th"):
        if cell.get_text(strip=True).casefold() != "player":
            continue
        header = cell.parent
        labels = [c.get_text(" ", strip=True).casefold() for c in header.find_all(["th", "td"], recursive=False)]
        if not all(labels.count(field) == 1 for field in required):
            continue
        table = header.find_parent("table")
        if table is None:
            continue
        indices = [labels.index(field) for field in required]
        lines = []
        for row in table.find_all("tr"):
            cells = row.find_all("td", recursive=False)
            if row.find_parent("table") is not table or len(cells) <= 1:
                continue
            if len(cells) <= max(indices):
                raise ValueError(f"Tennis Abstract : ligne {circuit} incomplète.")
            name, *ratings = [" ".join(cells[i].get_text(" ", strip=True).split()) for i in indices]
            line = " ".join([name, *(rating or "-" for rating in ratings)])
            if not name or not _valid_elo_row(line):
                raise ValueError(f"Tennis Abstract : classement {circuit} invalide pour {name!r}.")
            lines.append(line)
        if lines:
            return "\n".join(lines) + "\n"
    raise ValueError(f"Tennis Abstract : table {circuit} vide ou format non reconnu.")


def _read_cache(filepath: str) -> Optional[tuple[str, float]]:
    """Lit ensemble le contenu et l'âge de la copie locale, sans la rajeunir."""
    try:
        with open(filepath, encoding="utf-8-sig") as file_handle:
            age = time.time() - os.fstat(file_handle.fileno()).st_mtime
            content = file_handle.read().strip()
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError) as err:
        logger.warning("Cache ELO illisible (%s) : %s", filepath, err)
        return None
    if age >= 0 and content and all(_valid_elo_row(line) for line in content.splitlines()):
        return content + "\n", age
    logger.warning("Cache ELO invalide : %s", filepath)
    return None


async def elo_table(
    circuit: str,
    session: Optional[aiohttp.ClientSession] = None,
    ttl_seconds: int = ELO_CACHE_TTL_SECONDS,
) -> str:
    """Récupère la table ELO ATP/WTA depuis le cache disque ou Tennis Abstract."""
    cache_file = f"{circuit}_ELO.txt"
    cached = _read_cache(cache_file)
    if cached is not None and cached[1] <= ttl_seconds:
        return cached[0]

    url = f"https://www.tennisabstract.com/reports/{circuit.lower()}_elo_ratings.html"
    try:
        content = await EloFetcher.fetch_data(url, session=session)
    except requests.HTTPError as err:
        if err.response is None or err.response.status_code != 403:
            raise
        if cached is not None and cached[1] <= ELO_MAX_FALLBACK_AGE:
            logger.warning(
                "Tennis Abstract refuse le téléchargement %s (HTTP 403). "
                "Utilisation de %s, téléchargé il y a %.1f jours.",
                circuit, cache_file, cached[1] / 86400,
            )
            return cached[0]
        raise EloAccessDenied(
            f"Tennis Abstract refuse le téléchargement {circuit} (HTTP 403). "
            f"Aucun cache {cache_file} valide de 14 jours ou moins. "
            "Analyse différée ; relancez après rétablissement de l’accès."
        ) from err
    elo_str = _parse_elo_table(content, circuit)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=".", delete_on_close=False) as temp:
        temp.write(elo_str)
        temp.close()
        # Le fichier temporaire n'existe plus après le remplacement réussi.
        os.replace(temp.name, cache_file)
    return elo_str
