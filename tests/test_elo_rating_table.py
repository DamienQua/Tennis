import pytest

from data_providers.elo_finder import _parse_elo_table


def test_elo_report_finds_inner_table_and_preserves_surfaces():
    html = """
        <table><tr><th>Player</th><th>Elo</th></tr><tr><td>Other</td><td>2000</td></tr></table>
        <table><tr><td><table>
        <thead><tr><th>gElo</th><th>Player</th><th>hElo Rank</th><th>cElo</th><th>hElo</th></tr></thead>
        <tbody>
        <tr><td>1900</td><td><a>Iga&nbsp;Świątek</a></td><td>6</td><td>2100</td><td>2000</td></tr>
        <tr><td></td><td>Other Player</td><td>20</td><td>1800</td><td>1830</td></tr>
        </tbody></table></td></tr></table>
    """
    assert _parse_elo_table(html, "WTA") == "Iga Świątek 2000 2100 1900\nOther Player 1830 1800 -\n"


@pytest.mark.parametrize("body", [
    "<tr><td>Player</td><td>800</td></tr>",
    "<tr><td>A Player</td><td>error</td><td>2000</td><td>1800</td></tr>",
    "",
])
def test_invalid_or_empty_elo_table_fails_before_cache_write(body):
    headers = "<tr><th>Player</th><th>hElo</th><th>cElo</th><th>gElo</th></tr>"
    with pytest.raises(ValueError, match="ATP"):
        _parse_elo_table(f"<table>{headers}{body}</table>", "ATP")
