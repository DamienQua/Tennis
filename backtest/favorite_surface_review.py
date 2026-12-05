"""Recherche hors production : prix du favori, Elo de surface et correction du marché."""

import argparse
from pathlib import Path

import numpy as np
import pandas as pd
from openpyxl.styles import Alignment
from scipy.optimize import minimize
from scipy.special import expit, logit

from backtest.strategy_review import KEY, load_seasons


PRIMARY = "Favori surface + value"
VALUE = "Favori + value"
SURFACE = "Favori surface systématique"
MARKET = "Favori systématique"
ALPHA = "Alpha 5+ (règle originale)"
FEATURES = ["intercept", "intensite_marche", "elo_surface", "taux_surface", "alpha_moins_marche", "wta"]


def orient_favorites(matches):
    """Oriente par la cote, avant tout usage du résultat ; une égalité n'est pas un favori."""
    valid = (matches.book_w.gt(1) & matches.book_l.gt(1) & matches.book_w.ne(matches.book_l)
             & matches.model_w.gt(0) & matches.model_l.gt(0)
             & matches.strategy_signal.ne("Données historiques insuffisantes"))
    frame = matches.loc[valid].copy()
    win = frame.book_w.lt(frame.book_l)
    sign = np.where(win, 1, -1)
    frame["price"] = frame[["book_w", "book_l"]].min(axis=1)
    other = frame[["book_w", "book_l"]].max(axis=1)
    frame["market_prob"] = other / (other + frame.price)
    frame["won"] = win
    frame["favorite"] = frame.winner.where(win, frame.loser)
    alpha_w = frame.model_l / (frame.model_w + frame.model_l)
    frame["alpha_moins_marche"] = logit(alpha_w.where(win, 1 - alpha_w)) - logit(frame.market_prob)
    # Dix observations fictives à 50 % ramènent les petits échantillons vers un taux neutre.
    rate_w = (frame.surf_w * frame.n_w + 500) / (frame.n_w + 10)
    rate_l = (frame.surf_l * frame.n_l + 500) / (frame.n_l + 10)
    frame["taux_surface"] = sign * (rate_w - rate_l) / 20
    frame["elo_surface"] = sign * (frame.elo_w - frame.elo_l) / 200
    frame["surface_ok"] = (frame.taux_surface.gt(0) & frame.elo_surface.gt(0)
                           & frame[["n_w", "n_l"]].min(axis=1).ge(12))
    frame["intercept"] = 1.
    frame["intensite_marche"] = logit(frame.market_prob) - 0.75
    frame["wta"] = frame.circuit.eq("wta").astype(float)
    return frame


def fit_offset(train):
    """Régression logistique régularisée autour de la proba de marché sans marge."""
    x = train[FEATURES].to_numpy()
    y = train.won.to_numpy(dtype=float)
    offset = logit(train.market_prob.to_numpy())

    def objective(beta):
        z = offset + x @ beta
        loss = np.sum(np.logaddexp(0, z) - y * z) + 8 * (beta @ beta)
        gradient = x.T @ (expit(z) - y) + 16 * beta
        return loss, gradient

    fit = minimize(objective, np.zeros(len(FEATURES)), jac=True, method="L-BFGS-B")
    if not fit.success:
        raise RuntimeError(fit.message)
    return fit.x


def score(frame, models):
    years = frame.date.dt.year
    samples = []
    for year, beta in models.items():
        fold = frame.loc[years.eq(year) & frame.price.between(1.30, 2.00)].copy()
        fold["prob"] = expit(logit(fold.market_prob) + fold[FEATURES].to_numpy() @ beta)
        fold["ev"] = fold.prob * fold.price - 1
        # Prix demandé à un AUTRE opérateur, toutes choses égales à la référence.
        fold["cote_min_value_3pct"] = np.ceil(100 * 1.03 / fold.prob) / 100
        fold["pnl"] = np.where(fold.void, 0, np.where(fold.won, fold.price - 1, -1))
        samples.append(fold)
    return pd.concat(samples, ignore_index=True)


def measures(group, dates):
    settled = group.loc[~group.void]
    pnl = settled.pnl.sum()
    n = len(settled)
    lo = hi = np.nan
    if n and settled.date.dt.to_period("W").nunique() >= 2:
        weeks = pd.period_range(dates.min(), dates.max(), freq="W")
        series = settled.groupby(settled.date.dt.to_period("W")).pnl.agg(["sum", "count"])
        weekly = series.reindex(weeks, fill_value=0).to_numpy()
        idx = np.random.default_rng(42).integers(len(weeks), size=(5000, len(weeks)))
        totals = weekly[idx].sum(axis=1)
        finite = totals[:, 1] > 0
        lo, hi = np.percentile(100 * totals[finite, 0] / totals[finite, 1], [2.5, 97.5])
    return dict(paris=len(group), rembourses=len(group)-n, gagnes=int(settled.won.sum()),
                profit_u=round(pnl, 2), ROI_pct=100*pnl/n if n else np.nan,
                IC95_bas=lo, IC95_haut=hi)


def alpha_reference(matches):
    bets = matches.loc[matches.bet_placed].copy()
    bets["won"] = bets.bet_won.astype(bool)
    bets["pnl"] = np.where(bets.won, bets.book_w - 1, -1)
    return bets


def with_depth(frame, counts):
    frame = frame.copy()
    frame["date"] = pd.to_datetime(frame.date)
    merged = frame.merge(counts, on=KEY, how="left", validate="one_to_one")
    if merged[["n_w", "n_l"]].isna().any().any():
        raise ValueError("Effectifs de surface manquants")
    return merged


def run(root, out):
    raw, manifest = load_seasons(root)
    counts = pd.read_csv(out / "effectifs_surface.csv", parse_dates=["date"])
    data = with_depth(raw, counts).assign(void=False)
    favorites = orient_favorites(data)
    models, parameters = {}, []
    for year in range(2023, 2027):
        train = favorites.loc[favorites.date.dt.year < year]
        models[year] = fit_offset(train)
        parameters.append(dict(annee_test=year, fin_apprentissage=train.date.max(),
                               exemples=len(train), **dict(zip(FEATURES, models[year]))))
    scored = score(favorites, models)
    alpha = alpha_reference(data)
    strategies = {PRIMARY: scored[scored.surface_ok & scored.ev.ge(.03)],
                  VALUE: scored[scored.ev.ge(.03)], SURFACE: scored[scored.surface_ok],
                  MARKET: scored, ALPHA: alpha[alpha.date.dt.year >= 2023]}
    rows = []
    for rule, stream in strategies.items():
        for label, years in [("2023–25", (2023, 2025)), ("2023–26", (2023, 2026)),
                             *((str(y), (y, y)) for y in models)]:
            dates = scored.loc[scored.date.dt.year.between(*years), "date"]
            period = stream[stream.date.dt.year.between(*years)]
            for circuit in ("ATP+WTA", "atp", "wta"):
                group = period if circuit == "ATP+WTA" else period[period.circuit.eq(circuit)]
                rows.append(dict(strategie=rule, periode=label, circuit=circuit, **measures(group, dates)))

    diagnostics = []
    for year, group in scored.groupby(scored.date.dt.year):
        for source in ("market_prob", "prob"):
            p = group[source]
            y = group.won.to_numpy(dtype=float)
            diagnostics.append(dict(annee=year, modele=source, n=len(group), prevu=p.mean(),
                                    realise=y.mean(), brier=((p-y)**2).mean(),
                                    logloss=-(y*np.log(p) + (1-y)*np.log1p(-p)).mean()))
    alt = pd.read_excel(root / "prix_alternatifs.xlsx")
    alt["date"] = pd.to_datetime(alt.date)
    prices = data.merge(alt[KEY+["B365W", "B365L"]], on=KEY, validate="one_to_one", how="left", indicator=True)
    if not prices["_merge"].eq("both").all():
        raise ValueError("Clé de prix Bet365 manquante")
    prices["book_w"], prices["book_l"] = prices.B365W, prices.B365L
    b365 = score(orient_favorites(prices), models)
    retired = pd.read_excel(root / "non_completed.xlsx")
    retired = with_depth(retired[retired.void.notna() & retired.stats_ok], counts)
    retired["void"] = retired.void.astype(bool)
    ret = score(orient_favorites(retired), models)
    primary = strategies[PRIMARY]
    adjusted = primary.copy()
    adjusted.loc[adjusted.won, "pnl"] *= .95
    scenarios = {"Référence": primary, "Bet365 seul à la décision": b365[b365.ev.ge(.03) & b365.surface_ok],
                 "Gains nets par victoire réduits de 5 %": adjusted,
                 "Avec abandons de règlement connu": pd.concat([primary, ret[ret.ev.ge(.03) & ret.surface_ok]])}
    checks = []
    for name, stream in scenarios.items():
        for label, mask in (("2023–26", stream.date.dt.year >= 2023), ("2026", stream.date.dt.year == 2026)):
            dates = scored.date if label != "2026" else scored.loc[scored.date.dt.year == 2026, "date"]
            checks.append(dict(scenario=name, periode=label, **measures(stream[mask], dates)))
    protocol = [
        "2022 initialise les historiques et le premier modèle. Tests par année civile de 2023 à 2026 ; apprentissage sur les matchs terminés strictement antérieurs à chaque année.",
        "Favori = cote décimale la plus basse ; égalités exclues. Zone de pari 1,30 à 2,00, une unité fixe. Prix : paire Pinnacle, sinon Bet365.",
        "Double confirmation surface : avantage en Elo de surface et en taux de victoire de surface lissé ; au moins 12 matchs antérieurs de chaque côté sur la surface. Pas de matchs du jour.",
        "Le modèle ajuste les log-odds du marché sans marge avec l'Elo de surface, le taux de victoire de surface lissé, Alpha, le circuit et la force du favori. Pénalité L2 fixe.",
        "Value = p estimée × cote offerte − 1 ≥ 3 %. Les deux filtres sont définis avant les résultats. Témoins : sans filtre value, sans filtre surface, ni l'un ni l'autre ; Alpha original à une unité.",
        "Cote minimale indicative = 1,03 / p, arrondie au centième supérieur. À comparer à une offre indépendante au même instant, sans réutiliser cette offre pour estimer p. Un prix cible n'est pas un prix obtenu.",
        "Le ROI est le bénéfice / mises non remboursées. IC descriptifs : rééchantillonnage de semaines (5 000 tirages). Aucun ROI si zéro pari.",
        "2026 était déjà connue du précédent audit. Ne pas traiter ce test comme une validation prospective. Les cotes d'archives ne sont pas horodatées.",
        "Sensibilités : même modèle sans refit sur les prix Bet365, dégradation des gains, puis abandons réglables. Walkovers et résultats attribués exclus.",
    ]
    report = out / "Recherche_favoris_surface.xlsx"
    summary = pd.DataFrame(rows)
    cols = KEY + ["surface", "favorite", "price", "cote_min_value_3pct", "n_w", "n_l",
                  "market_prob", "prob", "ev", "surface_ok", "won", "pnl"]
    with pd.ExcelWriter(report, engine="openpyxl") as writer:
        summary.round(3).to_excel(writer, sheet_name="Résultats", index=False)
        pd.DataFrame(checks).round(3).to_excel(writer, sheet_name="Robustesse", index=False)
        primary[cols].to_excel(writer, sheet_name="Paris surface value", index=False)
        scored[cols].to_excel(writer, sheet_name="Favoris évalués", index=False)
        pd.DataFrame(diagnostics).to_excel(writer, sheet_name="Calibration", index=False)
        pd.DataFrame(parameters).to_excel(writer, sheet_name="Paramètres", index=False)
        pd.DataFrame({"Protocole": protocol}).to_excel(writer, sheet_name="Méthode", index=False)
        manifest.to_excel(writer, sheet_name="Sources", index=False)
        for sheet in writer.sheets.values():
            sheet.freeze_panes = "B2"
            sheet.auto_filter.ref = sheet.dimensions
            for col in sheet.iter_cols(max_row=min(sheet.max_row, 30)):
                width = max(len(str(cell.value)) for cell in col) + 2
                sheet.column_dimensions[col[0].column_letter].width = min(105, max(14, width))
        for row in list(writer.sheets["Méthode"].rows)[1:]:
            row[0].alignment = Alignment(wrap_text=True, vertical="center")
            writer.sheets["Méthode"].row_dimensions[row[0].row].height = 40
    print(summary.query("circuit == 'ATP+WTA' and periode in ('2023–26', '2026')").round(2).to_string(index=False))
    print(pd.DataFrame(checks).round(2).to_string(index=False))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("review_directory", type=Path)
    cli.add_argument("output_directory", type=Path)
    args = cli.parse_args()
    run(args.review_directory, args.output_directory)
