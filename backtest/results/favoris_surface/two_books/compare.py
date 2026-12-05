"""Rejeu fixe : python -m backtest.results.favoris_surface.two_books.compare."""

from pathlib import Path

import numpy as np
import pandas as pd

from backtest.strategy_review import KEY, load_seasons
from utils.helpers import normalize_surface

ROOT = Path(__file__).resolve().parents[2] / "strategy_review_2022_2026"
STAGES = {
    "2022–2024": (2022, 2024),
    "2025": (2025, 2025),
    "2026": (2026, 2026),
    "Total": (2022, 2026),
}


def observed_surface_history(root, matches):
    """Première date de jeu observée par circuit, surface et joueur."""
    first_dates = {}
    for circuit in ("atp", "wta"):
        manifest_path = (
            root / "baseline" / f"point_in_time_{circuit}_2026_alpha_5_plus_backtest.xlsx"
        )
        manifest = pd.read_excel(manifest_path, sheet_name="Archives")
        for item in manifest.itertuples(index=False):
            source = root / "baseline" / "archives" / item.snapshot / item.archive
            data = pd.read_excel(source, usecols=["Date", "Surface", "Winner", "Loser", "Comment"])
            played = data.loc[data.Comment.isin(["Completed", "Retired"])]
            players = played.melt(
                id_vars=["Date", "Surface"], value_vars=["Winner", "Loser"], value_name="player"
            )
            players["Surface"] = players.Surface.map(normalize_surface)
            for (p, surface), day in players.groupby(["player", "Surface"]).Date.min().items():
                key = (circuit, p, surface)
                first_dates[key] = min(first_dates.get(key, day), day)
    observed = []
    for row in matches.itertuples(index=False):
        surface = normalize_surface(row.surface)
        observed.append(
            all(
                first_dates.get((row.circuit, name, surface), pd.Timestamp.max) < row.date
                for name in (row.winner, row.loser)
            )
        )
    return observed


def compare(root=ROOT):
    frame, manifest = load_seasons(root)
    prices = pd.read_excel(root / "prix_alternatifs.xlsx")
    for data in (frame, prices):
        data["date"] = pd.to_datetime(data.date)
    frame = frame.merge(prices, on=KEY, how="outer", validate="one_to_one", indicator=True)
    if not frame["_merge"].eq("both").all():
        raise ValueError("Couverture des deux archives incohérente.")
    frame["surface_observed"] = observed_surface_history(root, frame)
    four_odds = frame[["PSW", "PSL", "B365W", "B365L"]]
    paired = (four_odds.gt(1) & np.isfinite(four_odds)).all(axis=1)
    shared_win = frame.PSW.lt(frame.PSL) & frame.B365W.lt(frame.B365L)
    shared_loss = frame.PSW.gt(frame.PSL) & frame.B365W.gt(frame.B365L)
    favorite = shared_win | shared_loss
    gap = (frame.elo_w - frame.elo_l).where(shared_win, frame.elo_l - frame.elo_w)
    price = frame.B365W.where(shared_win, frame.B365L)
    fair_p = frame.PSL.where(shared_win, frame.PSW) / (frame.PSW + frame.PSL)
    ev = price * fair_p - 1
    eligible = paired & favorite & gap.gt(0) & price.between(1.20, 2.00) & frame.surface_observed
    picks = frame.loc[eligible & ev.ge(0.02), KEY + ["surface"]].copy()
    picks["joueur"] = frame.winner.where(shared_win, frame.loser)
    picks["écart Elo surface"] = gap
    picks["prix B365"] = price
    picks["probabilité PS sans marge"] = fair_p
    picks["EV estimée (%)"] = ev * 100
    picks["gagné"] = shared_win
    picks["profit (u)"] = (price - 1).where(shared_win, -1)
    records = []
    for stage, (start, end) in STAGES.items():
        for circuit in ("ATP+WTA", "atp", "wta"):
            subset = frame.date.dt.year.between(start, end)
            if circuit != "ATP+WTA":
                subset &= frame.circuit.eq(circuit)
            bets = picks.loc[picks.index.isin(frame.index[subset])]
            records.append(
                {
                    "période": stage,
                    "circuit": circuit,
                    "matchs": int(subset.sum()),
                    "deux paires de prix": int((paired & subset).sum()),
                    "favoris de surface éligibles": int((eligible & subset).sum()),
                    "paris": len(bets),
                    "gagnés": int(bets["gagné"].sum()),
                    "profit (u)": round(bets["profit (u)"].sum(), 2),
                    "ROI (%)": round(100 * bets["profit (u)"].mean(), 2),
                }
            )
    result = pd.DataFrame(records)
    note = [
        "Expérience rétrospective, règles figées avant le calcul des rendements ; zéro optimisation.",
        "2022–24 : développement descriptif ; 2025 : validation ; 2026 : test, par date effective.",
        "Uniquement matchs terminés, favori commun strict, de 1,20 à 2,00 chez Bet365, écart d'Elo de surface > 0.",
        "Chaque joueur doit avoir au moins une rencontre strictement antérieure jouée sur la surface.",
        "Probabilité de référence : cote Pinnacle adverse / somme des 2 cotes Pinnacle. Pari si p × cote Bet365 ≥ 1,02.",
        "Mise fixe 1 unité. Aucune hypothèse de capitalisation. Non horodatées, les deux cotes ne sont pas prouvées simultanées.",
        "Les cotations sont rétrospectives, pas un prix disponible garanti ; 2026 a une couverture Pinnacle très limitée.",
    ]
    output = Path(__file__).with_name("Bi_book_favoris_surface.xlsx")
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        result.to_excel(writer, sheet_name="Bilan", index=False)
        picks.sort_values("date").to_excel(writer, sheet_name="Paris", index=False)
        pd.DataFrame({"Protocole": note}).to_excel(writer, sheet_name="Méthode", index=False)
        manifest.to_excel(writer, sheet_name="Provenance", index=False)
        for sheet in writer.sheets.values():
            sheet.freeze_panes = "B2"
            sheet.auto_filter.ref = sheet.dimensions
            for col in sheet.iter_cols(max_row=min(sheet.max_row, 30)):
                sheet.column_dimensions[col[0].column_letter].width = min(
                    125, max(13, 2 + max(len(str(cell.value)) for cell in col))
                )
    print(result.to_string(index=False))


if __name__ == "__main__":
    compare()
