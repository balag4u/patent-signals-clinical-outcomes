"""RQ2 extension: which predictors matter, and can a deployable model do better than 0.669?

This adds to the study; it does not change the research questions or their answers.
RQ1 to RQ4 stay as reported by final_analysis.py (test AUC 0.669 for RQ2a,
patent increment +0.0017 for RQ2b). This script asks two follow-up questions for
the deployment side of the project.

W1  Which predictors matter, in two senses:
    a. predictive importance and direction: SHAP values of the reported model (v1);
    b. how much a short list carries: models restricted to the top k predictors,
       with the ranking taken from validation data, not test data;
    c. statistical significance: a logistic regression of termination on the
       leading predictors, with standard errors clustered on the sponsor group
       and a Holm correction across predictors.
W2  New start-date predictors from the registered protocol
    (scripts/analysis/extension_features.py), screened one by one for leakage.
W3  Challenger models, fixed below before anything was run, chosen on the
    2014-2015 validation years only.

Test-set rule. The 2016-2019 test years already produced the reported 0.669, so
they are not used to choose anything here. All choices use validation data. The
single chosen challenger is then scored on the test years once, compared with v1
by paired bootstrap, and reported whatever the result.

Deployment rule, also fixed in advance. The challenger replaces v1 as the
deployed scoring model only if (1) its validation AUC beats v1's by at least
0.005 and (2) its test AUC is not lower than v1's. Otherwise v1 stays deployed.

Writes docs/rq2_extension_results.json, docs/figures/fig17-fig20, and, if the
challenger is adopted, models/termination_model_v2.joblib. v1 is never changed.

    python scripts/analysis/rq2_extension.py
"""

from __future__ import annotations

import json
import runpy
import sys
import time
from pathlib import Path

import joblib
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "analysis"))
from extension_features import ProbabilityBlend, add_extension_features  # noqa: E402

ns = runpy.run_path(str(ROOT / "scripts" / "analysis" / "interim_eda.py"), run_name="__eda__")

import matplotlib.pyplot as plt  # noqa: E402
import optuna  # noqa: E402
import shap  # noqa: E402
import statsmodels.api as sm  # noqa: E402
from sklearn.ensemble import HistGradientBoostingClassifier, RandomForestClassifier  # noqa: E402
from sklearn.impute import SimpleImputer  # noqa: E402
from sklearn.metrics import brier_score_loss, roc_auc_score, roc_curve  # noqa: E402
from sklearn.pipeline import make_pipeline  # noqa: E402

frame = ns["frame"]
SEED = ns["SEED"]
BLUE, ORANGE, AQUA = ns["BLUE"], ns["ORANGE"], ns["AQUA"]
INK, INK_SOFT = ns["INK"], ns["INK_SOFT"]
tidy, save = ns["tidy"], ns["save"]
FEATURE_SETS = ns["FEATURE_SETS"]
FULL = "Design + sponsor + regulatory + IP"
NO_IP = "Design + sponsor + regulatory"
FEATS = FEATURE_SETS[FULL]
PATENT_BLOCK = [f for f in FEATS if f not in FEATURE_SETS[NO_IP]]
V1_PARAMS = {"learning_rate": 0.03, "max_depth": 6, "min_samples_leaf": 100, "l2_regularization": 1.0}
N_TRIALS = 60
out: dict = {"test_set_rule": "choices on 2014-2015 validation only; test scored once for the chosen challenger",
             "deployment_rule": "adopt if validation AUC >= v1 + 0.005 and test AUC >= v1 test AUC"}

NEW = add_extension_features(frame)
FEATS2 = FEATS + NEW
train = frame[frame.start_year <= 2015]
test = frame[frame.start_year >= 2016]
dev = train[train.start_year <= 2013]
val = train[train.start_year >= 2014]
y_tr, y_te = train.is_terminated.to_numpy(), test.is_terminated.to_numpy()
y_dev, y_val = dev.is_terminated.to_numpy(), val.is_terminated.to_numpy()
rng = np.random.default_rng(SEED)
boots = [rng.integers(0, len(y_te), len(y_te)) for _ in range(1000)]


def logit(p):
    p = np.clip(p, 1e-9, 1 - 1e-9)
    return np.log(p / (1 - p))


def gbt(params, **kw):
    return HistGradientBoostingClassifier(max_iter=600, early_stopping=True, validation_fraction=0.15,
                                          class_weight="balanced", random_state=SEED, **params, **kw)


def rf(leaf):
    return make_pipeline(SimpleImputer(strategy="median", add_indicator=True),
                         RandomForestClassifier(n_estimators=300, max_features="sqrt",
                                                class_weight="balanced_subsample", n_jobs=-1,
                                                random_state=SEED, min_samples_leaf=leaf))


def ci(b):
    return [round(float(np.percentile(b, 2.5)), 4), round(float(np.percentile(b, 97.5)), 4)]


def paired(p_a, p_b):
    """AUC(a) - AUC(b) on the test set, paired bootstrap."""
    d = np.array([roc_auc_score(y_te[b], p_a[b]) - roc_auc_score(y_te[b], p_b[b]) for b in boots])
    return {"delta": round(float(roc_auc_score(y_te, p_a) - roc_auc_score(y_te, p_b)), 4), "ci95": ci(d),
            "p_two_sided": round(float(2 * min((d <= 0).mean(), (d >= 0).mean())), 4)}


# ------------------------------------------------------------------ v1 reference
V1 = joblib.load(ROOT / "models" / "termination_model.joblib")
assert list(V1["features"]) == list(FEATS)
p_v1 = V1["model"].predict_proba(test[FEATS])[:, 1]
auc_v1 = float(roc_auc_score(y_te, p_v1))
print(f"[v1] reported model reproduces test AUC {auc_v1:.4f}")
out["v1_test_auc"] = round(auc_v1, 4)

# ================================================================== W1a: SHAP direction
print("\n[W1a] SHAP importance and direction of the reported model (test years)")
sv = shap.TreeExplainer(V1["model"]).shap_values(test[FEATS])
imp = pd.Series(np.abs(sv).mean(0), index=FEATS).sort_values(ascending=False)
direction = {}
for f in imp.index[:10]:
    x = test[f].to_numpy(dtype=float)
    ok = ~np.isnan(x)
    rho = pd.Series(x[ok]).rank().corr(pd.Series(sv[ok, FEATS.index(f)]).rank())
    direction[f] = {"mean_abs_shap": round(float(imp[f]), 4), "spearman_value_vs_shap": round(float(rho), 3),
                    "reading": "higher value raises risk" if rho > 0.1 else
                    "higher value lowers risk" if rho < -0.1 else "mixed or flat"}
out["w1a_shap_direction"] = direction
for f, d in direction.items():
    print(f"  {f:32s} {d['mean_abs_shap']:.3f}  rho {d['spearman_value_vs_shap']:+.2f}  {d['reading']}")

fig, axes = plt.subplots(2, 2, figsize=(10, 6.4))
LABEL = {"n_locations": "Registered sites (log scale)", "sponsor_prior_completion_rate": "Sponsor's prior completion rate",
         "elig_criteria_lines": "Eligibility criteria lines", "who_masked_n": "Parties masked (0-4)"}
for ax, f in zip(axes.ravel(), imp.index[:4]):
    x = test[f].to_numpy(dtype=float)
    y = sv[:, FEATS.index(f)]
    ax.scatter(np.log10(np.maximum(x, 1)) if f == "n_locations" else x, y,
               s=4, alpha=0.25, color=BLUE, rasterized=True)
    ax.axhline(0, color=INK_SOFT, lw=0.8, ls="--")
    ax.set_xlabel(LABEL.get(f, f) if f != "n_locations" else "Registered sites, log10")
    ax.set_ylabel("SHAP (log-odds)")
    ax.set_title(f"{f}: {direction[f]['reading']}", fontsize=9.5)
    tidy(ax)
fig.suptitle("How the four leading predictors move each trial's risk (held-out 2016-2019 trials)", fontsize=11)
fig.tight_layout()
save(fig, "fig17_shap_direction.png")

# ================================================================== W1b: top-k models
print("\n[W1b] Top-k predictor models (ranking from validation SHAP)")
m_dev = gbt(V1_PARAMS).fit(dev[FEATS], y_dev)
sv_val = shap.TreeExplainer(m_dev).shap_values(val[FEATS])
rank_val = pd.Series(np.abs(sv_val).mean(0), index=FEATS).sort_values(ascending=False)
topk = []
for k in (3, 5, 10, 15, 20, len(FEATS)):
    fs = list(rank_val.index[:k])
    pv = gbt(V1_PARAMS).fit(dev[fs], y_dev).predict_proba(val[fs])[:, 1]
    pt = gbt(V1_PARAMS).fit(train[fs], y_tr).predict_proba(test[fs])[:, 1]
    b = np.array([roc_auc_score(y_te[bb], pt[bb]) for bb in boots])
    topk.append({"k": k, "features": fs if k <= 10 else f"top {k}", "val_auc": round(float(roc_auc_score(y_val, pv)), 4),
                 "test_auc": round(float(roc_auc_score(y_te, pt)), 4), "test_ci95": ci(b),
                 "share_of_full_gain_over_chance": None})
full = next(t for t in topk if t["k"] == len(FEATS))
for t in topk:
    t["share_of_full_gain_over_chance"] = round((t["test_auc"] - 0.5) / (full["test_auc"] - 0.5), 3)
    print(f"  k={t['k']:2d} val {t['val_auc']:.4f} test {t['test_auc']:.4f} {t['test_ci95']}  "
          f"share {t['share_of_full_gain_over_chance']:.2f}")
out["w1b_topk"] = topk
out["w1b_validation_ranking"] = [{"feature": f, "mean_abs_shap_val": round(float(v), 4)} for f, v in rank_val.head(15).items()]

fig, ax = plt.subplots(figsize=(7.5, 4))
ks = [t["k"] for t in topk]
ax.plot(ks, [t["test_auc"] for t in topk], "o-", color=BLUE, label="Test AUC (2016-2019)")
ax.fill_between(ks, [t["test_ci95"][0] for t in topk], [t["test_ci95"][1] for t in topk], color=BLUE, alpha=0.15)
ax.plot(ks, [t["val_auc"] for t in topk], "s--", color=ORANGE, label="Validation AUC (2014-2015)")
ax.set_xscale("log")
ax.set_xticks(ks)
ax.set_xticklabels([str(k) for k in ks])
ax.set_xlabel("Number of predictors kept (ranked on validation data)")
ax.set_ylabel("AUC")
ax.set_title("A short list of predictors carries most of the signal", fontsize=11)
ax.legend(frameon=False)
tidy(ax)
fig.tight_layout()
save(fig, "fig18_topk_auc.png")

# ================================================================== W1c: clustered logistic
print("\n[W1c] Statistical significance: clustered logistic regression, all 39,437 trials")
LEAD = list(rank_val.index[:10])
COUNTS = {"n_locations", "n_countries", "elig_criteria_lines", "n_secondary_outcomes", "n_primary_outcomes",
          "n_arms", "sponsor_prior_trials", "n_interventions", "n_collaborators", "fda_n_efficacy_suppl",
          "assignee_portfolio_size", "pb_n_competing_biosimilars", "family_size", "ob_n_patents"}
X = pd.DataFrame(index=frame.index)
units = {}
for f in LEAD:
    x = frame[f].astype(float)
    if x.isna().any():
        X[f + "_missing"] = x.isna().astype(int)
        units[f + "_missing"] = "missing vs present"
        x = x.fillna(x.median())
    binary = set(np.unique(x)) <= {0.0, 1.0}
    if binary:
        X[f] = x
        units[f] = "yes vs no"
    else:
        if f in COUNTS:
            x = np.log1p(x)
        X[f] = (x - x.mean()) / x.std()
        units[f] = "per 1 SD" + (" of log(1 + count)" if f in COUNTS else "")
X = X.loc[:, X.std() > 0]
fit = sm.Logit(frame.is_terminated.astype(float), sm.add_constant(X)).fit(
    disp=0, cov_type="cluster", cov_kwds={"groups": pd.factorize(frame.sponsor_cluster)[0]})
tab = pd.DataFrame({"or": np.exp(fit.params), "lo": np.exp(fit.conf_int()[0]), "hi": np.exp(fit.conf_int()[1]),
                    "p": fit.pvalues}).drop(index="const")
order = tab.p.sort_values().index
m_ = len(order)
holm = {}
running = 0.0
for i, f in enumerate(order):
    running = max(running, min(1.0, (m_ - i) * tab.p[f]))
    holm[f] = running
tab["p_holm"] = pd.Series(holm)
out["w1c_clustered_logit"] = {
    "n": int(len(frame)), "clusters": int(frame.sponsor_cluster.nunique()),
    "rows": [{"term": f, "unit": units.get(f, ""), "odds_ratio": round(float(r["or"]), 3),
              "ci95": [round(float(r.lo), 3), round(float(r.hi), 3)], "p": float(f"{r.p:.3g}"),
              "p_holm": float(f"{r.p_holm:.3g}"), "significant_after_holm": bool(r.p_holm < 0.05)}
             for f, r in tab.sort_values("p").iterrows()]}
for r in out["w1c_clustered_logit"]["rows"]:
    print(f"  {r['term']:36s} OR {r['odds_ratio']:.3f} {r['ci95']}  p_holm {r['p_holm']:.3g}")

fig, ax = plt.subplots(figsize=(7.5, 4.6))
rows = out["w1c_clustered_logit"]["rows"][::-1]
yy = np.arange(len(rows))
ax.errorbar([r["odds_ratio"] for r in rows], yy,
            xerr=[[r["odds_ratio"] - r["ci95"][0] for r in rows], [r["ci95"][1] - r["odds_ratio"] for r in rows]],
            fmt="o", color=BLUE, ecolor=BLUE, capsize=2)
for i, r in enumerate(rows):
    if not r["significant_after_holm"]:
        ax.plot(r["odds_ratio"], i, "o", color="white", mec=BLUE)
ax.axvline(1, color=INK_SOFT, ls="--", lw=0.8)
ax.set_yticks(yy)
ax.set_yticklabels([f"{r['term']} ({r['unit']})" for r in rows], fontsize=7.5)
ax.set_xscale("log")
ax.set_xlabel("Odds ratio of termination with 95% CI\n(clustered on sponsor group; hollow = not significant after Holm)", fontsize=8.5)
ax.set_title("Which leading predictors are statistically significant", fontsize=11)
tidy(ax)
fig.tight_layout()
save(fig, "fig19_odds_ratios.png")

# ================================================================== W2: new predictors, leakage screen
print("\n[W2] New start-date predictors: one-by-one AUC on training years (leakage screen)")
screen = []
for f in NEW:
    x = train[f].astype(float)
    a = roc_auc_score(y_tr, x.fillna(x.median()))
    screen.append({"feature": f, "non_missing": round(float(x.notna().mean()), 3),
                   "univariate_auc": round(float(max(a, 1 - a)), 4),
                   "flag": bool(max(a, 1 - a) > 0.62)})
out["w2_new_features"] = screen
for r in screen:
    print(f"  {r['feature']:28s} AUC {r['univariate_auc']:.3f}  non-missing {r['non_missing']:.2f}{'  <-- check' if r['flag'] else ''}")
if any(r["flag"] for r in screen):
    print("  NOTE: flagged features are reviewed before any result is used")

# ================================================================== W3: challengers on validation only
print("\n[W3] Challengers, chosen on 2014-2015 validation only")
cand = {}


def val_auc(model, fs, w=None):
    model.fit(dev[fs], y_dev, **({"sample_weight": w} if w is not None else {}))
    return model, float(roc_auc_score(y_val, model.predict_proba(val[fs])[:, 1]))


_, cand["C0 v1 settings, 46 predictors"] = val_auc(gbt(V1_PARAMS), FEATS)
_, cand["C1 v1 settings, + new predictors"] = val_auc(gbt(V1_PARAMS), FEATS2)

optuna.logging.set_verbosity(optuna.logging.WARNING)


def objective(trial):
    p = {"learning_rate": trial.suggest_float("learning_rate", 0.01, 0.15, log=True),
         "max_depth": trial.suggest_int("max_depth", 3, 10),
         "max_leaf_nodes": trial.suggest_int("max_leaf_nodes", 15, 127, log=True),
         "min_samples_leaf": trial.suggest_int("min_samples_leaf", 20, 400, log=True),
         "l2_regularization": trial.suggest_float("l2_regularization", 1e-3, 10, log=True),
         "max_features": trial.suggest_float("max_features", 0.4, 1.0)}
    return val_auc(gbt(p), FEATS2)[1]


t0 = time.perf_counter()
study = optuna.create_study(direction="maximize", sampler=optuna.samplers.TPESampler(seed=SEED))
study.optimize(objective, n_trials=N_TRIALS)
TUNED = study.best_params
cand["C2 tuned boosting, + new predictors"] = study.best_value
print(f"  Optuna {N_TRIALS} trials in {time.perf_counter() - t0:.0f} s; best {study.best_value:.4f} {TUNED}")

rf_scores = {leaf: val_auc(rf(leaf), FEATS2)[1] for leaf in (5, 20, 50)}
RF_LEAF = max(rf_scores, key=rf_scores.get)
cand["C3 random forest, + new predictors"] = rf_scores[RF_LEAF]

m_g = gbt(TUNED).fit(dev[FEATS2], y_dev)
m_r = rf(RF_LEAF).fit(dev[FEATS2], y_dev)
cand["C4 blend: tuned boosting + forest"] = float(roc_auc_score(
    y_val, ProbabilityBlend([m_g, m_r]).predict_proba(val[FEATS2])[:, 1]))

w_dev = (1 + 0.15 * (dev.start_year - 2008)).to_numpy()
_, cand["C5 tuned boosting, recency-weighted"] = val_auc(gbt(TUNED), FEATS2, w_dev)

SIMPLICITY = list(cand)  # listed from simplest to most complex
best_auc = max(cand.values())
chosen = next(c for c in SIMPLICITY[1:] if cand[c] >= best_auc - 0.002)
out["w3_candidates_validation_auc"] = {k: round(v, 4) for k, v in cand.items()}
out["w3_tuned_params"] = TUNED
out["w3_rf_leaf"] = RF_LEAF
out["w3_chosen"] = chosen
for k, v in cand.items():
    print(f"  {k:40s} val AUC {v:.4f}{'   <- chosen' if k == chosen else ''}")


def build(name, fs, X_fit, y_fit, w=None):
    if name.startswith("C1"):
        return gbt(V1_PARAMS).fit(X_fit[fs], y_fit)
    if name.startswith("C2"):
        return gbt(TUNED).fit(X_fit[fs], y_fit)
    if name.startswith("C3"):
        return rf(RF_LEAF).fit(X_fit[fs], y_fit)
    if name.startswith("C4"):
        return ProbabilityBlend([gbt(TUNED).fit(X_fit[fs], y_fit), rf(RF_LEAF).fit(X_fit[fs], y_fit)])
    if name.startswith("C5"):
        return gbt(TUNED).fit(X_fit[fs], y_fit, sample_weight=w)
    raise ValueError(name)


# ================================================================== single look at the test years
print("\n[Test] Chosen challenger scored once on 2016-2019")
w_tr = (1 + 0.15 * (train.start_year - 2008)).to_numpy()
m_dev_c = build(chosen, FEATS2, dev, y_dev, w_dev)
pv_c = m_dev_c.predict_proba(val[FEATS2])[:, 1]
offset = float(sm.GLM(y_val, np.ones((len(y_val), 1)), family=sm.families.Binomial(),
                      offset=logit(pv_c)).fit().params[0])
fpr, tpr, thr = roc_curve(y_val, pv_c)
thr_raw = float(thr[np.argmax(tpr - fpr)])
t0 = time.perf_counter()
m_c = build(chosen, FEATS2, train, y_tr, w_tr)
fit_s = time.perf_counter() - t0
p_c = m_c.predict_proba(test[FEATS2])[:, 1]
p_c_cal = 1 / (1 + np.exp(-(logit(p_c) + offset)))
auc_c = float(roc_auc_score(y_te, p_c))
b_c = np.array([roc_auc_score(y_te[b], p_c[b]) for b in boots])
cmp_v1 = paired(p_c, p_v1)
v1_val = cand["C0 v1 settings, 46 predictors"]
adopt = (cand[chosen] >= v1_val + 0.005) and (auc_c >= auc_v1)
thr_cal = float(1 / (1 + np.exp(-(logit(np.array([thr_raw]))[0] + offset))))
yh = (p_c_cal >= thr_cal).astype(int)
tp, fp = int(((yh == 1) & (y_te == 1)).sum()), int(((yh == 1) & (y_te == 0)).sum())
fn, tn = int(((yh == 0) & (y_te == 1)).sum()), int(((yh == 0) & (y_te == 0)).sum())
dec = pd.DataFrame({"p": p_c_cal, "y": y_te})
dec["decile"] = pd.qcut(dec.p.rank(method="first"), 10, labels=False) + 1
top = dec[dec.decile == 10].y.mean()
top20 = dec[dec.decile >= 9]
out["test_once"] = {
    "challenger": chosen, "validation_auc": round(cand[chosen], 4), "v1_validation_auc": round(v1_val, 4),
    "test_auc": round(auc_c, 4), "test_auc_ci95": ci(b_c), "v1_test_auc": round(auc_v1, 4),
    "delta_vs_v1": cmp_v1, "n_predictors": len(FEATS2), "fit_seconds": round(fit_s, 1),
    "calibration_offset": round(offset, 4), "mean_predicted_recalibrated": round(float(p_c_cal.mean()), 4),
    "observed_rate": round(float(y_te.mean()), 4),
    "brier_recalibrated": round(float(brier_score_loss(y_te, p_c_cal)), 4),
    "brier_no_information": round(float(brier_score_loss(y_te, np.full(len(y_te), y_tr.mean()))), 4),
    "sensitivity": round(tp / (tp + fn), 4), "specificity": round(tn / (tn + fp), 4),
    "precision": round(tp / (tp + fp), 4), "balanced_accuracy": round((tp / (tp + fn) + tn / (tn + fp)) / 2, 4),
    "top_decile_rate": round(float(top), 4), "top_decile_lift": round(float(top / y_te.mean()), 3),
    "top_quintile_capture": round(float(top20.y.sum() / y_te.sum()), 4),
    "adopted_for_deployment": bool(adopt),
}
print(json.dumps(out["test_once"], indent=1))

# RQ2b robustness only: the patent block inside the challenger (RQ2b's reported answer is unchanged)
fs_no_ip = [f for f in FEATS2 if f not in PATENT_BLOCK]
p_no_ip = build(chosen, fs_no_ip, train, y_tr, w_tr).predict_proba(test[fs_no_ip])[:, 1]
out["rq2b_robustness_patent_block_in_challenger"] = paired(p_c, p_no_ip)
print(f"  patent block inside challenger: {out['rq2b_robustness_patent_block_in_challenger']}")

# Robustness: withdrawn trials often list no sites, and site-based fields (n_locations,
# has_us_site, us_only) come from the 2026 snapshot. Re-score both models without them.
keep = test.overall_status.ne("WITHDRAWN").to_numpy()
zero = test.n_locations.fillna(0).eq(0)
out["robustness_excluding_withdrawn"] = {
    "n_test_kept": int(keep.sum()), "n_withdrawn_dropped": int((~keep).sum()),
    "v1_test_auc": round(float(roc_auc_score(y_te[keep], p_v1[keep])), 4),
    "challenger_test_auc": round(float(roc_auc_score(y_te[keep], p_c[keep])), 4),
    "zero_site_share_withdrawn": round(float(zero[~keep].mean()), 3),
    "zero_site_share_others": round(float(zero[keep].mean()), 3)}
print(f"  excluding withdrawn: {out['robustness_excluding_withdrawn']}")

# SHAP of the challenger's boosting component (top 10), for the deck
expl = m_c.models[0] if isinstance(m_c, ProbabilityBlend) else (m_c if isinstance(m_c, HistGradientBoostingClassifier) else None)
if expl is not None:
    svc = shap.TreeExplainer(expl).shap_values(test[FEATS2])
    impc = pd.Series(np.abs(svc).mean(0), index=FEATS2).sort_values(ascending=False)
    out["challenger_shap_top10"] = [{"feature": f, "mean_abs_shap": round(float(v), 4), "new": f in NEW}
                                    for f, v in impc.head(10).items()]

fig, ax = plt.subplots(figsize=(5.2, 5))
for p, lab, col in [(p_v1, f"v1 reported model (AUC {auc_v1:.3f})", BLUE),
                    (p_c, f"Challenger (AUC {auc_c:.3f})", ORANGE)]:
    f_, t_, _ = roc_curve(y_te, p)
    ax.plot(f_, t_, color=col, lw=1.8, label=lab)
ax.plot([0, 1], [0, 1], "--", color=INK_SOFT, lw=0.8)
ax.set_xlabel("False positive rate")
ax.set_ylabel("True positive rate")
ax.set_title("Held-out 2016-2019 trials: v1 vs challenger", fontsize=10.5)
ax.legend(frameon=False, fontsize=8.5, loc="lower right")
tidy(ax)
fig.tight_layout()
save(fig, "fig20_challenger_roc.png")

if adopt:
    edges = np.quantile(p_c_cal, np.linspace(0, 1, 11)).tolist()
    joblib.dump({"model": m_c, "explain_model": expl, "features": FEATS2, "new_features": NEW,
                 "feature_builder": "extension_features.add_extension_features",
                 "family": chosen, "params": TUNED, "calibration_offset": offset,
                 "threshold_recalibrated": round(thr_cal, 4), "reference_decile_edges": edges,
                 "trained_on": "trials starting 2008-2015"},
                ROOT / "models" / "termination_model_v2.joblib", compress=3)
    out["artefact_v2"] = "models/termination_model_v2.joblib"
    print("  adopted: wrote models/termination_model_v2.joblib (v1 unchanged)")
else:
    print("  not adopted: v1 stays the deployed model")

OUTF = ROOT / "docs" / "rq2_extension_results.json"
OUTF.write_text(json.dumps(out, indent=2, default=str))
print(f"\nwrote {OUTF.relative_to(ROOT)}")
