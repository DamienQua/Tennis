"""Compare les variantes sur les exports annuels : python -m backtest.strategy_review DOSSIER."""

import argparse
from pathlib import Path

import numpy as np
import pandas as pd
from openpyxl.styles import Alignment, Font

from strategy.alpha_strategy import (
    MAX_BOOK_ODDS, MIN_BOOK_ODDS, MIN_ELO_GAP, MIN_EV_THRESHOLD,
    calculate_kelly_stake, model_probabilities,
)

BASE = "Alpha 5+"
STRICT = "Alpha EV > 8 %"
BLEND = "Moitié modèle / moitié marché"
ELO = "Elo seul"
RULES = (BASE, STRICT, BLEND, ELO)
KEY = ["circuit", "date", "tournament", "winner", "loser"]


def load_seasons(root):
    frames, manifests = [], []
    for circuit in ("atp", "wta"):
        for year in range(2022, 2027):
            path = root / "baseline" / f"point_in_time_{circuit}_{year}_alpha_5_plus_backtest.xlsx"
            with pd.ExcelFile(path) as book:
                frames.append(pd.read_excel(book, sheet_name="AllMatches").assign(circuit=circuit, season=year))
                manifests.append(pd.read_excel(book, sheet_name="Archives"))
    return pd.concat(frames, ignore_index=True), pd.concat(manifests).drop_duplicates(["archive", "sha256"])


def bets_for_matches(frame, rules, *, check_official=False):
    """Seul le côté avec avantage Elo peut satisfaire le filtre, indépendamment de l'ordre W/L."""
    bets = []
    for r in frame.itertuples(index=False):
        complete = r.strategy_signal != "Données historiques insuffisantes"
        prob_w, prob_l = model_probabilities(r.model_w, r.model_l)
        gap = abs(r.elo_w - r.elo_l)
        eligible = complete and prob_w > 0 and min(r.elo_w, r.elo_l) > 0 and gap >= MIN_ELO_GAP
        win = r.elo_w > r.elo_l
        price, other = (r.book_w, r.book_l) if win else (r.book_l, r.book_w)
        official_found = False
        if eligible and MIN_BOOK_ODDS <= price <= MAX_BOOK_ODDS and other > 1:
            p = prob_w if win else prob_l
            market = other / (price + other)
            probabilities = {BASE: p, STRICT: p, BLEND: (p + market) / 2, ELO: 1 / (1 + 10 ** (-gap / 400))}
            for rule in rules:
                prob = probabilities[rule]
                ev = price * prob - 1
                if ev <= (0.08 if rule == STRICT else MIN_EV_THRESHOLD):
                    continue
                stake = calculate_kelly_stake(prob, price)
                void = getattr(r, "void", False)
                pnl = 0 if void else round(stake * (price - 1), 2) if win else -stake
                bets.append(dict(rule=rule, date=r.date, circuit=r.circuit, season=r.season,
                                 tournament=r.tournament, surface=r.surface, winner=r.winner, loser=r.loser,
                                 selected=r.winner if win else r.loser, price=price, probability=prob,
                                 stake=stake, pnl=pnl, win=win and not void, void=void))
                if rule == BASE:
                    official_found = True
                    if check_official and not np.isclose(pnl, r.pnl):
                        raise ValueError(f"P&L officiel divergent : {r.date} {r.winner}")
        if check_official and official_found != bool(r.bet_placed):
            raise ValueError(f"Signal officiel divergent : {r.date} {r.winner}")
    return pd.DataFrame(bets)


def summarize(bets):
    if bets.empty:
        return dict(bets=0, wins=0, void=0, stake=0, pnl=0, roi_pct=np.nan)
    settled = bets.loc[~bets.void]
    stake = settled.stake.sum()
    daily = settled.groupby("date").pnl.sum().cumsum()
    return dict(bets=len(bets), wins=int(settled.win.sum()), void=int(bets.void.sum()),
                stake=round(stake, 2), pnl=round(settled.pnl.sum(), 2),
                roi_pct=100 * settled.pnl.sum() / stake if stake else np.nan,
                flat_roi_pct=100 * (settled.win * settled.price - 1).mean(),
                drawdown_units=(daily.cummax().clip(lower=0) - daily).max())


def paired_intervals(bets, candidate, dates):
    weeks = pd.period_range(dates.min(), dates.max(), freq="W")
    values = []
    for rule in (BASE, candidate):
        active = bets.loc[(bets.rule == rule) & ~bets.void]
        weekly = active.groupby(active.date.dt.to_period("W"))[["pnl", "stake"]].sum()
        values.append(weekly.reindex(weeks, fill_value=0).to_numpy())
    # Mêmes semaines rééchantillonnées pour les deux règles (paris souvent communs).
    draws = np.random.default_rng(2022).integers(len(weeks), size=(10000, len(weeks)))
    rois = []
    for value in values:
        totals = value[draws].sum(axis=1)
        rois.append(100 * totals[:, 0] / np.where(totals[:, 1] > 0, totals[:, 1], np.nan))
    return {name: np.nanpercentile(array, [2.5, 97.5]) for name, array in
            ((BASE, rois[0]), (candidate, rois[1]), ("Différence (points de ROI)", rois[1] - rois[0]))}


def review(root):
    frame, archives = load_seasons(root)
    frame["date"] = pd.to_datetime(frame.date)
    if frame.duplicated(KEY).any():
        raise ValueError("Rencontre dupliquée dans les exports")
    bets = bets_for_matches(frame, RULES, check_official=True)
    train = bets[bets.date.dt.year <= 2024]
    candidates, exploratory = [], []
    for rule in RULES[1:]:
        subset = train[train.rule == rule]
        candidate = (summarize(subset)["roi_pct"], rule)
        exploratory.append(candidate)
        if all((subset.circuit == c).sum() >= 100 for c in ("atp", "wta")):
            candidates.append(candidate)
    # Si aucun échantillon ne suffit, garder le meilleur uniquement comme témoin descriptif.
    # Le résultat futur ne le rend pas admissible a posteriori.
    _, chosen = max(candidates or exploratory)
    rows = []
    stages = {"Développement 2022–24": (2022, 2024), "Validation 2025": (2025, 2025),
              "Test 2026": (2026, 2026), "Total 2022–26": (2022, 2026)}
    for stage, (start, end) in stages.items():
        for rule in RULES if end == 2024 else (BASE, chosen):
            selected = bets[(bets.rule == rule) & bets.date.dt.year.between(start, end)]
            for circuit in ("ATP+WTA", "atp", "wta"):
                sample = selected if circuit == "ATP+WTA" else selected[selected.circuit == circuit]
                rows.append(dict(stage=stage, rule=rule, circuit=circuit, **summarize(sample)))
    periods = pd.DataFrame(rows)
    annual = [dict(season=season, circuit=circuit, rule=rule, **summarize(group))
              for (season, circuit, rule), group in bets[bets.rule.isin((BASE, chosen))].groupby(
                  ["season", "circuit", "rule"])]
    test = bets[bets.date.dt.year == 2026]
    intervals = paired_intervals(test, chosen, frame.loc[frame.date.dt.year == 2026, "date"])
    sensitivity = []
    def add_scenario(label, stream):
        for rule in (BASE, chosen):
            for name, (start, end) in stages.items():
                sub = stream[(stream.rule == rule) & stream.date.dt.year.between(start, end)]
                sensitivity.append(dict(scenario=label, stage=name, rule=rule, **summarize(sub)))
    alt = pd.read_excel(root / "prix_alternatifs.xlsx")
    alt["date"] = pd.to_datetime(alt.date)
    alt["circuit"] = alt.circuit.str.lower()
    priced = frame.merge(alt[KEY + ["B365W", "B365L"]], on=KEY, how="left", validate="one_to_one", indicator=True)
    if not priced["_merge"].eq("both").all() or len(priced) != len(alt):
        raise ValueError("Couverture des prix différente de celle des exports")
    priced["book_w"], priced["book_l"] = priced.B365W.fillna(0), priced.B365L.fillna(0)
    add_scenario("Bet365 seul (sélection et règlement)", bets_for_matches(priced, (BASE, chosen)))
    slipped = bets.copy()
    slipped["pnl"] = np.where(slipped.win, (slipped.price - 1) * 0.95 * slipped.stake, -slipped.stake).round(2)
    add_scenario("Signaux fixes : gains nets par victoire réduits de 5 %", slipped)
    retired = pd.read_excel(root / "non_completed.xlsx")
    retired = retired.loc[retired.void.notna() & retired.stats_ok].copy()
    retired["void"] = retired.void.astype(bool)
    retired["circuit"] = retired.circuit.str.lower()
    retired["date"] = pd.to_datetime(retired.date)
    retired_bets = bets_for_matches(retired, (BASE, chosen))
    add_scenario("Avec abandons ; remboursement avant un set complet", pd.concat([bets, retired_bets]))
    path = root / "Bilan_strategies_ATP_WTA_2022_2026.xlsx"
    notes = [
        ("Périmètre", f"{len(frame)} matchs terminés, dix classeurs saisonniers ; aucun résultat du jour dans les statistiques."),
        ("Sélection", "Trois variantes fixées avant comparaison. Meilleur ROI 2022–24 avec ≥100 paris par circuit. Aucune optimisation sur 2025–26."),
        ("Variante retenue pour examen", chosen),
        ("Admissibilité au seuil d'effectif", "Oui" if candidates else "Non : aucun candidat ne satisfait le seuil. Comparaison ultérieure exploratoire, sans changement de stratégie."),
        ("Variantes", "Même plage 1,40–2,50, avantage Elo ≥150. Seuil EV 3 %, sauf variante stricte à 8 %."),
        ("Modèles", "Mixte : 50 % proba Alpha, 50 % proba marché sans marge. Elo seul : 1/(1+10^(-écart/400))."),
        ("Mise", "Quart de Kelly plafonné à 3 unités sur une référence fixe de 100. Pas de capitalisation. ROI = profit / mises non remboursées."),
        ("Périodes", "Validation et test selon la date réelle, détail annuel selon le classeur de saison, y compris les ouvertures de décembre."),
        ("Incertitude", "IC descriptifs à 95 % sur 2026, 10 000 tirages de semaines appariées, non corrigés des tests multiples."),
        ("Limites", "Historique amorcé en 2022. Cotes de clôture Pinnacle puis Bet365 ; pas d'horodatage d'exécution. Données live et archivées différentes."),
        ("Attribution", "Les probabilités de base utilisent les poids admissibles à la date du match, sinon les poids par défaut. Les dossiers ont été examinés rétrospectivement."),
        ("Détail", "Journal et agrégats principaux : matchs terminés uniquement. Sensibilités : Bet365 seul, dégradation des gains, puis inclusion des abandons."),
    ]
    with pd.ExcelWriter(path, engine="openpyxl") as writer:
        overview = periods.loc[
            (periods.circuit == "ATP+WTA") & periods.rule.isin((BASE, chosen)),
            ["stage", "rule", "bets", "wins", "stake", "pnl", "roi_pct"],
        ].copy()
        overview.columns = ["Période", "Stratégie", "Paris", "Gagnés", "Mises (u)", "Résultat (u)", "ROI (%)"]
        overview.round(2).to_excel(writer, sheet_name="Bilan", index=False)
        pd.DataFrame(notes, columns=["Rubrique", "Description"]).to_excel(writer, sheet_name="Méthode", index=False)
        periods.to_excel(writer, sheet_name="Comparaison", index=False)
        pd.DataFrame(annual).to_excel(writer, sheet_name="Par saison", index=False)
        pd.DataFrame(intervals, index=["Borne basse", "Borne haute"]).to_excel(writer, sheet_name="IC test 2026")
        pd.DataFrame(sensitivity).to_excel(writer, sheet_name="Sensibilité", index=False)
        bets[bets.rule.isin((BASE, chosen))].sort_values("date").to_excel(writer, sheet_name="Paris simulés", index=False)
        archives.to_excel(writer, sheet_name="Sources", index=False)
        for ws in writer.sheets.values():
            ws.freeze_panes = "B2"
            ws.auto_filter.ref = ws.dimensions
            for col in ws.iter_cols(max_row=min(ws.max_row, 30)):
                ws.column_dimensions[col[0].column_letter].width = min(110, max(13, 2 + max(len(str(cell.value)) for cell in col)))
        method = writer.sheets["Méthode"]
        for row in list(method.rows)[1:]:
            row[1].alignment = Alignment(wrap_text=True, vertical="center")
            method.row_dimensions[row[0].row].height = 32
        summary = writer.sheets["Bilan"]
        summary.auto_filter.ref = summary.dimensions
        if not candidates:
            summary.cell(summary.max_row + 2, 1, "Décision : aucune variante admissible.").font = Font(bold=True)
    print(periods[periods.circuit == "ATP+WTA"].round(2).to_string(index=False))
    print("IC 2026 :", intervals)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    review(parser.parse_args().directory)
