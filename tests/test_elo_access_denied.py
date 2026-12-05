import os
import time
from unittest.mock import AsyncMock, MagicMock, patch

import requests
import pytest

import main as pipeline
from data_providers.elo_finder import EloAccessDenied, elo_table


def denied_response(status=403):
    response = requests.Response()
    response.status_code = status
    response.raw = MagicMock()
    return response


def write_cache(folder, circuit, content, days):
    path = folder / f"{circuit}_ELO.txt"
    path.write_text(content, encoding="utf-8")
    timestamp = time.time() - days * 86400
    os.utime(path, (timestamp, timestamp))
    return path


@pytest.mark.asyncio
async def test_real_main_flow_continues_after_403_without_refreshing_fallback(tmp_path, monkeypatch, caplog):
    monkeypatch.chdir(tmp_path)
    atp = write_cache(tmp_path, "ATP", "Carlos Alcaraz 2174 2110 -\n", 13)
    wta = write_cache(tmp_path, "WTA", "Iga Swiatek 2000 2100 1900\n", 0)
    old_mtime = atp.stat().st_mtime_ns
    get = MagicMock(return_value=denied_response())
    monkeypatch.setattr(requests, "get", get)
    config = MagicMock()
    batch = AsyncMock(return_value="")
    with (
        patch.object(pipeline, "create_session_config", return_value=config),
        patch.object(pipeline.aiohttp, "ClientSession"),
        patch.object(pipeline, "TennisDatabase"), patch.object(pipeline, "login", new=AsyncMock()),
        patch.object(pipeline, "fetch_match_previews", new=AsyncMock(return_value=({}, []))),
        patch.object(pipeline, "process_matches", new=batch), patch.object(pipeline, "_notify_daily_results"),
    ):
        await pipeline.main([])
    assert batch.await_args.kwargs["atp_elo"] == atp.read_text(encoding="utf-8")
    assert batch.await_args.kwargs["wta_elo"] == wta.read_text(encoding="utf-8")
    assert atp.stat().st_mtime_ns == old_mtime
    assert get.call_count == 1
    assert "HTTP 403" in caplog.text and "13.0 jours" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(("data", "days"), [(None, 0), ("A Player 2000 1900 1800", 15),
                                         ("<html>Access denied</html>", 2)])
async def test_403_without_usable_same_circuit_cache(tmp_path, monkeypatch, data, days):
    monkeypatch.chdir(tmp_path)
    write_cache(tmp_path, "WTA", "B Player 2000 1800 1700", 1)
    if data is not None:
        write_cache(tmp_path, "ATP", data, days)
    get = MagicMock(return_value=denied_response())
    monkeypatch.setattr(requests, "get", get)
    with pytest.raises(EloAccessDenied, match="ATP.*HTTP 403"):
        await elo_table("ATP")
    assert get.call_count == 1


@pytest.mark.asyncio
async def test_other_permanent_http_error_is_not_hidden_by_cache(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    write_cache(tmp_path, "ATP", "A Player 2000 1900 1800", 2)
    get = MagicMock(return_value=denied_response(404))
    monkeypatch.setattr(requests, "get", get)
    with pytest.raises(requests.HTTPError) as err:
        await elo_table("ATP")
    assert err.value.response.status_code == 404
    assert get.call_count == 1
