import numpy as np
import pandas as pd

from backtest.favorite_surface_review import FEATURES, orient_favorites, score


def test_favorite_prediction_independent_of_archive_winner_position():
    common = dict(date=pd.Timestamp("2025-01-03"), circuit="atp", strategy_signal="PAS OK", void=False)
    stats = dict(book=(1.6, 2.4), model=(1.4, 2.3), elo=(1750, 1570), surf=(62, 54), n=(40, 35))
    records = []
    for reverse in (False, True):
        sides = ("Adversaire", "Favori") if reverse else ("Favori", "Adversaire")
        row = dict(common, winner=sides[0], loser=sides[1])
        for field, pair in stats.items():
            row[field + "_w"], row[field + "_l"] = reversed(pair) if reverse else pair
        records.append(row)
    oriented = orient_favorites(pd.DataFrame(records))
    assert oriented.favorite.tolist() == ["Favori", "Favori"]
    assert oriented.won.tolist() == [True, False]
    assert oriented.surface_ok.all()
    np.testing.assert_allclose(oriented[FEATURES].iloc[0], oriented[FEATURES].iloc[1])
    predictions = score(oriented, {2025: np.zeros(len(FEATURES))})
    np.testing.assert_allclose(predictions.prob, 0.6)
    np.testing.assert_allclose(predictions.cote_min_value_3pct, 1.72)
