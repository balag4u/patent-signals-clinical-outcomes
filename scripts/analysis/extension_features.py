"""Extra start-date predictors for the RQ2 deployment extension.

Every field used here is part of the registered protocol (design, population,
purpose, sites' countries, conditions), so it is known at or before trial start.
Nothing here uses dates, status, enrolment or results, which are recorded later.
Like the original design fields, the values come from the September 2026
registry snapshot rather than the protocol version at start (see Limitations).

Used by scripts/analysis/rq2_extension.py and, for a model trained with these
features, by scripts/deploy/score_trials.py.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

AREAS = ["Oncology", "Neurology & Psychiatry", "Infectious Disease", "Metabolic & Endocrine", "Cardiovascular"]


def _age_years(s: pd.Series) -> pd.Series:
    """'18 Years' -> 18.0, '6 Months' -> 0.5; missing means no limit (NaN)."""
    out = pd.Series(np.nan, index=s.index, dtype=float)
    v = s.fillna("").astype(str).str.strip()
    num = pd.to_numeric(v.str.extract(r"^([\d.]+)")[0], errors="coerce")
    unit = v.str.extract(r"([A-Za-z]+)$")[0].str.lower().fillna("")
    scale = unit.map(lambda u: 1.0 if u.startswith("year") else 1 / 12 if u.startswith("month")
                     else 1 / 52 if u.startswith("week") else 1 / 365 if u.startswith("day")
                     else 1 / 8760 if u.startswith("hour") else np.nan)
    out[:] = num * scale
    return out


def add_extension_features(df: pd.DataFrame) -> list[str]:
    """Add the new columns to df in place and return their names."""
    new = []
    area = df["therapeutic_area"].astype(str)
    for a in AREAS:
        c = "area_" + a.lower().replace(" & ", "_").replace(" ", "_")
        df[c] = (area == a).astype(int)
        new.append(c)
    im = df["intervention_model"].astype(str)
    for c, vals in [("im_single_group", ["SINGLE_GROUP"]), ("im_crossover", ["CROSSOVER"]),
                    ("im_sequential_or_factorial", ["SEQUENTIAL", "FACTORIAL"])]:
        df[c] = im.isin(vals).astype(int)
        new.append(c)
    pp = df["primary_purpose"].astype(str)
    for c, vals in [("pp_prevention", ["PREVENTION"]), ("pp_supportive_care", ["SUPPORTIVE_CARE"]),
                    ("pp_diagnostic_basic_other", ["DIAGNOSTIC", "BASIC_SCIENCE", "OTHER",
                                                   "HEALTH_SERVICES_RESEARCH", "SCREENING", "DEVICE_FEASIBILITY"])]:
        df[c] = pp.isin(vals).astype(int)
        new.append(c)
    df["single_sex"] = df["sex"].isin(["FEMALE", "MALE"]).astype(int)
    df["healthy_volunteers_flag"] = pd.to_numeric(df["healthy_volunteers"], errors="coerce").fillna(0).astype(int)
    df["min_age_years"] = _age_years(df["min_age"])
    df["max_age_years"] = _age_years(df["max_age"])
    df["includes_children"] = (df["min_age_years"].fillna(0) < 18).astype(int)
    df["elig_criteria_chars_n"] = pd.to_numeric(df["elig_criteria_chars"], errors="coerce")
    df["n_conditions"] = df["conditions"].fillna("").astype(str).map(lambda x: len([t for t in x.split("|") if t]))
    ctry = df["countries"].fillna("").astype(str)
    df["has_us_site"] = ctry.str.contains(r"(?:^|\|)United States(?:\||$)").astype(int)
    df["us_only"] = (ctry == "United States").astype(int)
    df["has_nondrug_component"] = df["intervention_types"].fillna("").astype(str).str.contains(
        "PROCEDURE|RADIATION|DEVICE|BEHAVIORAL|DIETARY|GENETIC|OTHER").astype(int)
    new += ["single_sex", "healthy_volunteers_flag", "min_age_years", "max_age_years", "includes_children",
            "elig_criteria_chars_n", "n_conditions", "has_us_site", "us_only", "has_nondrug_component"]
    return new


class ProbabilityBlend:
    """Average of the predicted probabilities of several fitted classifiers."""

    def __init__(self, models):
        self.models = models

    def predict_proba(self, X):
        return np.mean([m.predict_proba(X) for m in self.models], axis=0)
