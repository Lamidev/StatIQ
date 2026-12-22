"""
StatIQ Market-Implied Poisson & Dixon-Coles Fair Price Engine
=============================================================
Implements the institutional 6-step football pricing framework:
  1. Strip bookmaker overround from liquid main lines (1X2, Main O/U, Asian Handicap).
  2. Numerically invert (lambda_home, lambda_away) that best reproduces those liquid fair lines.
  3. Build a Dixon-Coles adjusted bivariate Poisson score matrix P(i, j).
  4. Sum cells to derive a unified Fair Price Sheet for every market on the match
     (1X2, DC, O/U 0.5..5.5, BTTS, Team Goals, Clean Sheet, Win to Nil, Combos, Handicaps, 1H O/U).
  5. Compare live SportyBet secondary/thin markets against the Fair Price Sheet to flag
     genuine mathematical mispricings (edge > margin + model error) with Quarter-Kelly sizing.
  6. Support lineup/injury lambda-shock recomputation (60-minute pre-kickoff news window).
"""

import math
import re
from typing import Any, Dict, List, Optional, Tuple

from app.models.dixon_coles import DixonColesEngine


# ── Margin Removal & Statistical Utilities ──────────────────────────────────

def strip_overround_odds(odds_list: List[float]) -> Tuple[List[float], float]:
    """
    Converts decimal odds into fair probabilities summing to 1.0.
    Returns (fair_probs, overround).
    """
    raw_probs = [1.0 / max(float(o), 1.001) for o in odds_list]
    total = sum(raw_probs)
    if total <= 0:
        n = len(odds_list) or 1
        return ([1.0 / n] * n, 0.0)
    return ([p / total for p in raw_probs], round(total - 1.0, 5))


def strip_overround_probs(probs_list: List[float]) -> Tuple[List[float], float]:
    """Normalizes raw prices/probabilities (e.g. prediction market cents) to sum to 1.0."""
    total = sum(max(float(p), 0.0) for p in probs_list)
    if total <= 0:
        n = len(probs_list) or 1
        return ([1.0 / n] * n, 0.0)
    return ([max(float(p), 0.0) / total for p in probs_list], round(total - 1.0, 5))


def beta_shrinkage(wins: int, total: int, prior_alpha: float = 2.0, prior_beta: float = 2.0) -> float:
    """
    Bayesian Beta-Binomial shrinkage for small-sample form streaks.
    Example: 7 wins in 10 with Beta(2,2) prior -> (7 + 2) / (10 + 4) = 64.3% (instead of raw 70%).
    """
    w = max(0, int(wins))
    n = max(w, int(total))
    return round((w + prior_alpha) / (n + prior_alpha + prior_beta), 4)


def fractional_kelly(fair_prob: float, decimal_odds: float, fraction: float = 0.25, max_cap: float = 0.05) -> float:
    """
    Computes Fractional Kelly stake share (default Quarter-Kelly = 0.25x, capped at 5%).
    Returns 0.0 if edge <= 0.
    """
    b = float(decimal_odds) - 1.0
    if b <= 0.01 or fair_prob <= 0.0 or fair_prob >= 1.0:
        return 0.0
    full_k = (fair_prob * b - (1.0 - fair_prob)) / b
    if full_k <= 0.0:
        return 0.0
    return round(min(max_cap, full_k * fraction), 4)


# ── Core Dixon-Coles Grid Evaluation Helpers ────────────────────────────────

def _eval_matrix_targets(
    matrix: Dict[Tuple[int, int], float],
    ou_lines: List[Tuple[float, float]],
    spread_lines: List[Tuple[float, float]],
    fair_1x2: Optional[Tuple[float, float, float]],
    weight_1x2: float = 1.0,
) -> float:
    """Computes weighted squared probability error between score matrix and liquid fair lines."""
    err = 0.0

    # 1. Total Goals O/U targets: list of (line, fair_over_prob)
    for line, target_over in ou_lines:
        p_over = sum(p for (i, j), p in matrix.items() if (i + j) > line)
        err += 2.5 * ((p_over - target_over) ** 2)

    # 2. Asian Handicap / Spread targets: list of (home_hcp, fair_home_cover_prob)
    # Example: home_hcp = -2.5 means home must win by 3+ goals (i - j > 2.5)
    for hcp, target_cover in spread_lines:
        p_cover = sum(p for (i, j), p in matrix.items() if (i - j + hcp) > 0)
        err += 2.5 * ((p_cover - target_cover) ** 2)

    # 3. 1X2 targets
    if fair_1x2 is not None:
        p_h = sum(p for (i, j), p in matrix.items() if i > j)
        p_d = sum(p for (i, j), p in matrix.items() if i == j)
        p_a = sum(p for (i, j), p in matrix.items() if i < j)
        err += weight_1x2 * (
            (p_h - fair_1x2[0]) ** 2
            + (p_d - fair_1x2[1]) ** 2
            + (p_a - fair_1x2[2]) ** 2
        )

    return err


def solve_market_lambdas(
    odds_1x2: Optional[Tuple[float, float, float]] = None,
    fair_1x2: Optional[Tuple[float, float, float]] = None,
    ou_odds: Optional[List[Tuple[float, float, float]]] = None,
    ou_fair_probs: Optional[List[Tuple[float, float]]] = None,
    spread_odds: Optional[List[Tuple[float, float, float]]] = None,
    spread_fair_probs: Optional[List[Tuple[float, float]]] = None,
    rho: float = -0.08,
) -> Dict[str, Any]:
    """
    Numerically solves for the market-implied (lambda_home, lambda_away) under Dixon-Coles Poisson.

    Inputs (provide odds OR already-stripped fair probs):
      - odds_1x2: (home_odds, draw_odds, away_odds)
      - ou_odds:  [(line, over_odds, under_odds), ...]
      - spread_odds: [(home_handicap, home_odds, away_odds), ...] e.g. (-1.5, 1.95, 1.85)
      - rho: Dixon-Coles low-score correlation parameter (0.0 = plain Poisson, -0.08 = mild DC)

    Returns dict with lambda_home, lambda_away, expected_total_goals, fit_rmse, overrounds.
    """
    overrounds: Dict[str, float] = {}

    f_1x2 = fair_1x2
    if f_1x2 is None and odds_1x2 and all(o and float(o) > 1.01 for o in odds_1x2):
        stripped, ov = strip_overround_odds(list(odds_1x2))
        f_1x2 = (stripped[0], stripped[1], stripped[2])
        overrounds["1x2"] = ov

    f_ou: List[Tuple[float, float]] = list(ou_fair_probs or [])
    for item in (ou_odds or []):
        line, o_over, o_under = item
        if o_over and o_under and float(o_over) > 1.01 and float(o_under) > 1.01:
            stripped, ov = strip_overround_odds([float(o_over), float(o_under)])
            f_ou.append((float(line), stripped[0]))
            overrounds[f"ou_{line}"] = ov

    f_spread: List[Tuple[float, float]] = list(spread_fair_probs or [])
    for item in (spread_odds or []):
        hcp, o_h, o_a = item
        if o_h and o_a and float(o_h) > 1.01 and float(o_a) > 1.01:
            stripped, ov = strip_overround_odds([float(o_h), float(o_a)])
            f_spread.append((float(hcp), stripped[0]))
            overrounds[f"spread_{hcp}"] = ov

    if not f_1x2 and not f_ou and not f_spread:
        return {
            "lambda_home": 1.45,
            "lambda_away": 1.15,
            "expected_total_goals": 2.60,
            "fit_rmse": 1.0,
            "overrounds": {},
            "source": "FALLBACK_DEFAULT",
        }

    engine = DixonColesEngine(max_goals=10, rho=rho)

    # When both Total O/U and Spread are provided, rely primarily on them (per sharp-market method)
    # and use 1X2 lightly; when Spread is absent, 1X2 + O/U jointly pin (lam_h, lam_a).
    w_1x2 = 0.25 if (f_ou and f_spread) else 1.5

    # Stage 1: Fast coarse 2D grid search (0.25 .. 4.25 step 0.40) -> 121 evaluations (~0.4ms)
    best_lh, best_la = 1.40, 1.15
    best_err = float("inf")

    grid_vals = [0.25 + 0.40 * k for k in range(11)]  # 0.25 to 4.25
    for lh in grid_vals:
        for la in grid_vals:
            mat = engine.generate_score_matrix(lh, la)
            e = _eval_matrix_targets(mat, f_ou, f_spread, f_1x2, weight_1x2=w_1x2)
            if e < best_err:
                best_err = e
                best_lh, best_la = lh, la

    # Stage 2: Multi-scale pattern search refinement (step 0.20 -> 0.002)
    step = 0.20
    directions = [
        (1, 0), (-1, 0), (0, 1), (0, -1),
        (1, 1), (1, -1), (-1, 1), (-1, -1),
    ]
    while step >= 0.002:
        improved = False
        for dh, da in directions:
            cand_h = max(0.10, min(5.50, best_lh + dh * step))
            cand_a = max(0.10, min(5.50, best_la + da * step))
            mat = engine.generate_score_matrix(cand_h, cand_a)
            e = _eval_matrix_targets(mat, f_ou, f_spread, f_1x2, weight_1x2=w_1x2)
            if e < best_err:
                best_err = e
                best_lh, best_la = cand_h, cand_a
                improved = True
        if not improved:
            step *= 0.5

    n_terms = len(f_ou) + len(f_spread) + (3 if f_1x2 else 0)
    rmse = math.sqrt(best_err / max(1, n_terms))

    return {
        "lambda_home": round(best_lh, 3),
        "lambda_away": round(best_la, 3),
        "expected_total_goals": round(best_lh + best_la, 3),
        "rho": rho,
        "fit_rmse": round(rmse, 5),
        "overrounds": overrounds,
        "fair_1x2_input": f_1x2,
        "has_directional_anchor": bool(f_1x2 or f_spread),
        "source": "MARKET_IMPLIED_POISSON",
    }


def _fair_odd(prob: float) -> Optional[float]:
    if prob <= 0.001:
        return None
    return round(1.0 / prob, 3)


def build_fair_price_sheet(
    lam_home: float,
    lam_away: float,
    rho: float = -0.08,
    first_half_share: float = 0.455,
) -> Dict[str, Any]:
    """
    Computes a complete unified Fair Price Sheet from a single Dixon-Coles score matrix.
    Every market probability and fair decimal odd is derived from the exact same grid.
    """
    engine = DixonColesEngine(max_goals=10, rho=rho)
    mat = engine.generate_score_matrix(lam_home, lam_away)

    p_home = sum(p for (i, j), p in mat.items() if i > j)
    p_draw = sum(p for (i, j), p in mat.items() if i == j)
    p_away = sum(p for (i, j), p in mat.items() if i < j)

    p_btts_yes = sum(p for (i, j), p in mat.items() if i >= 1 and j >= 1)
    p_btts_no = 1.0 - p_btts_yes

    over_under = {}
    for line in [0.5, 1.5, 2.5, 3.5, 4.5, 5.5]:
        p_o = sum(p for (i, j), p in mat.items() if (i + j) > line)
        p_u = 1.0 - p_o
        over_under[str(line)] = {
            "over_prob": round(p_o, 4),
            "over_fair_odds": _fair_odd(p_o),
            "under_prob": round(p_u, 4),
            "under_fair_odds": _fair_odd(p_u),
        }

    team_goals = {}
    for side, idx in [("home", 0), ("away", 1)]:
        for line in [0.5, 1.5, 2.5]:
            p_o = sum(p for score, p in mat.items() if score[idx] > line)
            team_goals[f"{side}_over_{line}"] = {
                "prob": round(p_o, 4),
                "fair_odds": _fair_odd(p_o),
            }

    p_home_cs = sum(p for (i, j), p in mat.items() if j == 0)
    p_away_cs = sum(p for (i, j), p in mat.items() if i == 0)
    p_home_wtn = sum(p for (i, j), p in mat.items() if i > 0 and j == 0)
    p_away_wtn = sum(p for (i, j), p in mat.items() if j > 0 and i == 0)

    p_home_btts = sum(p for (i, j), p in mat.items() if i > j and j >= 1)
    p_away_btts = sum(p for (i, j), p in mat.items() if j > i and i >= 1)
    p_home_o25 = sum(p for (i, j), p in mat.items() if i > j and (i + j) > 2.5)
    p_away_o25 = sum(p for (i, j), p in mat.items() if j > i and (i + j) > 2.5)
    p_home_or_o25 = sum(p for (i, j), p in mat.items() if (i > j) or ((i + j) > 2.5))
    p_away_or_o25 = sum(p for (i, j), p in mat.items() if (j > i) or ((i + j) > 2.5))

    handicaps = {}
    for hcp in [-2.5, -1.5, -0.5, 0.5, 1.5]:
        p_hc = sum(p for (i, j), p in mat.items() if (i - j + hcp) > 0)
        handicaps[f"home_{hcp:+.1f}"] = {
            "prob": round(p_hc, 4),
            "fair_odds": _fair_odd(p_hc),
        }

    # 1st Half scaled Dixon-Coles grid (45.5% of match goal intensity)
    fh_mat = engine.generate_score_matrix(lam_home * first_half_share, lam_away * first_half_share)
    p_1h_o05 = sum(p for (i, j), p in fh_mat.items() if (i + j) > 0.5)
    p_1h_o15 = sum(p for (i, j), p in fh_mat.items() if (i + j) > 1.5)

    top_scores = sorted(mat.items(), key=lambda kv: -kv[1])[:5]

    return {
        "lambda_home": round(lam_home, 3),
        "lambda_away": round(lam_away, 3),
        "expected_total_goals": round(lam_home + lam_away, 3),
        "rho": rho,
        "1x2": {
            "home": {"prob": round(p_home, 4), "fair_odds": _fair_odd(p_home)},
            "draw": {"prob": round(p_draw, 4), "fair_odds": _fair_odd(p_draw)},
            "away": {"prob": round(p_away, 4), "fair_odds": _fair_odd(p_away)},
        },
        "double_chance": {
            "1X": {"prob": round(p_home + p_draw, 4), "fair_odds": _fair_odd(p_home + p_draw)},
            "X2": {"prob": round(p_away + p_draw, 4), "fair_odds": _fair_odd(p_away + p_draw)},
            "12": {"prob": round(p_home + p_away, 4), "fair_odds": _fair_odd(p_home + p_away)},
        },
        "over_under": over_under,
        "btts": {
            "yes": {"prob": round(p_btts_yes, 4), "fair_odds": _fair_odd(p_btts_yes)},
            "no": {"prob": round(p_btts_no, 4), "fair_odds": _fair_odd(p_btts_no)},
        },
        "team_goals": team_goals,
        "clean_sheet": {
            "home": {"prob": round(p_home_cs, 4), "fair_odds": _fair_odd(p_home_cs)},
            "away": {"prob": round(p_away_cs, 4), "fair_odds": _fair_odd(p_away_cs)},
        },
        "win_to_nil": {
            "home": {"prob": round(p_home_wtn, 4), "fair_odds": _fair_odd(p_home_wtn)},
            "away": {"prob": round(p_away_wtn, 4), "fair_odds": _fair_odd(p_away_wtn)},
        },
        "combos": {
            "home_and_btts": {"prob": round(p_home_btts, 4), "fair_odds": _fair_odd(p_home_btts)},
            "away_and_btts": {"prob": round(p_away_btts, 4), "fair_odds": _fair_odd(p_away_btts)},
            "home_and_over_2.5": {"prob": round(p_home_o25, 4), "fair_odds": _fair_odd(p_home_o25)},
            "away_and_over_2.5": {"prob": round(p_away_o25, 4), "fair_odds": _fair_odd(p_away_o25)},
            "home_or_over_2.5": {"prob": round(p_home_or_o25, 4), "fair_odds": _fair_odd(p_home_or_o25)},
            "away_or_over_2.5": {"prob": round(p_away_or_o25, 4), "fair_odds": _fair_odd(p_away_or_o25)},
        },
        "handicaps": handicaps,
        "first_half": {
            "over_0.5": {"prob": round(p_1h_o05, 4), "fair_odds": _fair_odd(p_1h_o05)},
            "under_0.5": {"prob": round(1.0 - p_1h_o05, 4), "fair_odds": _fair_odd(1.0 - p_1h_o05)},
            "over_1.5": {"prob": round(p_1h_o15, 4), "fair_odds": _fair_odd(p_1h_o15)},
            "under_1.5": {"prob": round(1.0 - p_1h_o15, 4), "fair_odds": _fair_odd(1.0 - p_1h_o15)},
        },
        "top_exact_scores": [
            {"score": f"{i}-{j}", "prob": round(p, 4), "fair_odds": _fair_odd(p)}
            for (i, j), p in top_scores
        ],
    }


def simulate_lineup_shock(
    lam_home: float,
    lam_away: float,
    delta_home: float = 0.0,
    delta_away: float = 0.0,
    rho: float = -0.08,
) -> Dict[str, Any]:
    """
    Computes how lineup/injury/red-card news shifting (lam_home, lam_away) impacts
    1X2 vs. Goal Markets (O/U 2.5, 3.5, 1H O0.5) and Spreads.
    """
    base = build_fair_price_sheet(lam_home, lam_away, rho=rho)
    new_lh = max(0.15, lam_home + delta_home)
    new_la = max(0.15, lam_away + delta_away)
    shocked = build_fair_price_sheet(new_lh, new_la, rho=rho)

    return {
        "base_lambdas": {"home": round(lam_home, 3), "away": round(lam_away, 3)},
        "shocked_lambdas": {"home": round(new_lh, 3), "away": round(new_la, 3)},
        "deltas_pct": {
            "home_win": round((shocked["1x2"]["home"]["prob"] - base["1x2"]["home"]["prob"]) * 100, 2),
            "away_win": round((shocked["1x2"]["away"]["prob"] - base["1x2"]["away"]["prob"]) * 100, 2),
            "over_2.5": round((shocked["over_under"]["2.5"]["over_prob"] - base["over_under"]["2.5"]["over_prob"]) * 100, 2),
            "over_3.5": round((shocked["over_under"]["3.5"]["over_prob"] - base["over_under"]["3.5"]["over_prob"]) * 100, 2),
            "btts_yes": round((shocked["btts"]["yes"]["prob"] - base["btts"]["yes"]["prob"]) * 100, 2),
            "1h_over_0.5": round((shocked["first_half"]["over_0.5"]["prob"] - base["first_half"]["over_0.5"]["prob"]) * 100, 2),
            "home_-1.5": round((shocked["handicaps"]["home_-1.5"]["prob"] - base["handicaps"]["home_-1.5"]["prob"]) * 100, 2),
        },
        "base_sheet": base,
        "shocked_sheet": shocked,
    }


def extract_liquid_lines_from_sportybet(
    raw_markets: Any,
    ev_summary: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Extracts liquid 1X2 (Market 1), Main Over/Under (Market 18), and Asian Handicap (Market 16)
    from a SportyBet event's markets payload for lambda inversion.
    """
    if isinstance(raw_markets, dict):
        mkts = list(raw_markets.values())
    elif isinstance(raw_markets, list):
        mkts = raw_markets
    else:
        mkts = []

    odds_1x2 = None
    ou_odds: List[Tuple[float, float, float]] = []
    spread_odds: List[Tuple[float, float, float]] = []

    for m in mkts:
        if not isinstance(m, dict):
            continue
        if m.get("status") not in (0, "0", "ACTIVE", "active", None):
            continue
        mid = str(m.get("market_id") or m.get("id") or "").strip()
        spec = str(m.get("specifier") or "").strip()
        outcomes = m.get("outcomes") or []
        if isinstance(outcomes, dict):
            outcomes = list(outcomes.values())

        if mid == "1":
            oh = od = oa = None
            for oc in outcomes:
                if str(oc.get("isActive", "1")) != "1":
                    continue
                oid = str(oc.get("outcome_id") or oc.get("id") or "")
                desc = str(oc.get("selection_name") or oc.get("desc") or "").strip().lower()
                try:
                    ov = float(oc.get("odds") or oc.get("oddsValue") or 0)
                except (TypeError, ValueError):
                    ov = 0
                if ov <= 1.01:
                    continue
                if oid == "1" or desc in ("home", "1"):
                    oh = ov
                elif oid == "2" or desc in ("draw", "x"):
                    od = ov
                elif oid == "3" or desc in ("away", "2"):
                    oa = ov
            if oh and od and oa:
                odds_1x2 = (oh, od, oa)

        elif mid == "18":
            lm = re.search(r"total=(\d+\.?\d*)", spec)
            if not lm:
                continue
            line_val = float(lm.group(1))
            if line_val not in (1.5, 2.5, 3.5, 4.5):
                continue
            oo = ou = None
            for oc in outcomes:
                if str(oc.get("isActive", "1")) != "1":
                    continue
                oid = str(oc.get("outcome_id") or oc.get("id") or "")
                desc = str(oc.get("selection_name") or oc.get("desc") or "").lower()
                try:
                    ov = float(oc.get("odds") or oc.get("oddsValue") or 0)
                except (TypeError, ValueError):
                    ov = 0
                if ov <= 1.01:
                    continue
                if oid == "12" or "over" in desc:
                    oo = ov
                elif oid == "13" or "under" in desc:
                    ou = ov
            if oo and ou:
                ou_odds.append((line_val, oo, ou))

        elif mid == "16":
            hm = re.search(r"hcp=([+-]?\d+\.?\d*)", spec)
            if not hm:
                continue
            hcp_val = float(hm.group(1))
            # Only half-goal Asian handicaps (no push) for clean binary inversion
            if abs((hcp_val * 2) % 2 - 1.0) > 1e-6:
                continue
            oh = oa = None
            for oc in outcomes:
                if str(oc.get("isActive", "1")) != "1":
                    continue
                oid = str(oc.get("outcome_id") or oc.get("id") or "")
                desc = str(oc.get("selection_name") or oc.get("desc") or "").lower()
                try:
                    ov = float(oc.get("odds") or oc.get("oddsValue") or 0)
                except (TypeError, ValueError):
                    ov = 0
                if ov <= 1.01:
                    continue
                if oid == "1714" or "home" in desc:
                    oh = ov
                elif oid == "1715" or "away" in desc:
                    oa = ov
            if oh and oa:
                spread_odds.append((hcp_val, oh, oa))

    # Fallback to event summary 1X2 if Market 1 was absent/suspended in raw_markets
    # Ignore SportyBetIngestionService's synthetic placeholder (2.5, 3.0, 2.5)
    if odds_1x2 is None and isinstance(ev_summary, dict):
        try:
            eh = float(ev_summary.get("odds_home") or 0)
            ed = float(ev_summary.get("odds_draw") or 0)
            ea = float(ev_summary.get("odds_away") or 0)
            is_placeholder = (abs(eh - 2.5) < 1e-6 and abs(ed - 3.0) < 1e-6 and abs(ea - 2.5) < 1e-6)
            if not is_placeholder and eh > 1.01 and ed > 1.01 and ea > 1.01:
                odds_1x2 = (eh, ed, ea)
        except (TypeError, ValueError):
            pass

    # Keep the most balanced (closest to 2.0/2.0) main O/U and main Spread line
    if ou_odds:
        ou_odds.sort(key=lambda x: abs(x[1] - x[2]))
        ou_odds = ou_odds[:2]
    if spread_odds:
        spread_odds.sort(key=lambda x: abs(x[1] - x[2]))
        spread_odds = spread_odds[:1]

    return {"odds_1x2": odds_1x2, "ou_odds": ou_odds, "spread_odds": spread_odds}


def scan_sportybet_mispricings(
    fair_sheet: Dict[str, Any],
    raw_markets: Any,
    min_edge: float = 0.025,
    has_directional_anchor: bool = True,
) -> List[Dict[str, Any]]:
    """
    Compares live SportyBet secondary/combo/1H/BTTS/Team-Goal markets against the
    Market-Implied Dixon-Coles Fair Price Sheet to surface positive-EV mispricings.
    """
    if isinstance(raw_markets, dict):
        mkts = list(raw_markets.values())
    elif isinstance(raw_markets, list):
        mkts = raw_markets
    else:
        mkts = []

    opportunities: List[Dict[str, Any]] = []

    def _check(market_name: str, selection: str, fair_p: float, offered_odds: float, m_id: str, o_id: str, spec: str):
        if not fair_p or offered_odds < 1.15 or offered_odds >= 12.0:
            return
        implied_p = 1.0 / offered_odds
        edge = fair_p - implied_p
        if edge >= min_edge:
            ev_pct = (fair_p * offered_odds - 1.0) * 100.0
            opportunities.append({
                "market_name": market_name,
                "selection_name": selection,
                "market_id": m_id,
                "outcome_id": o_id,
                "specifier": spec,
                "offered_odds": round(offered_odds, 2),
                "fair_odds": _fair_odd(fair_p),
                "fair_prob": round(fair_p, 4),
                "implied_prob": round(implied_p, 4),
                "edge_pct": round(edge * 100.0, 2),
                "ev_pct": round(ev_pct, 2),
                "quarter_kelly_pct": round(fractional_kelly(fair_p, offered_odds, 0.25) * 100.0, 2),
            })

    for m in mkts:
        if not isinstance(m, dict):
            continue
        if m.get("status") not in (0, "0", "ACTIVE", "active", None):
            continue
        mid = str(m.get("market_id") or m.get("id") or "").strip()
        spec = str(m.get("specifier") or "").strip()
        outcomes = m.get("outcomes") or []
        if isinstance(outcomes, dict):
            outcomes = list(outcomes.values())

        for oc in outcomes:
            if str(oc.get("isActive", "1")) != "1":
                continue
            oid = str(oc.get("outcome_id") or oc.get("id") or "").strip()
            desc = str(oc.get("selection_name") or oc.get("desc") or "").strip()
            desc_l = desc.lower()
            try:
                ov = float(oc.get("odds") or oc.get("oddsValue") or 0)
            except (TypeError, ValueError):
                continue
            if ov <= 1.05:
                continue

            # Market 29: BTTS (GG/NG)
            if mid == "29":
                if oid == "74" or desc_l == "yes":
                    _check("GG/NG (BTTS)", "Yes", fair_sheet["btts"]["yes"]["prob"], ov, mid, oid, spec)
                elif oid == "76" or desc_l == "no":
                    _check("GG/NG (BTTS)", "No", fair_sheet["btts"]["no"]["prob"], ov, mid, oid, spec)

            # Market 68: 1st Half Over/Under
            elif mid == "68":
                lm = re.search(r"total=(\d+\.?\d*)", spec)
                if lm and lm.group(1) in ("0.5", "1.5"):
                    key = f"over_{lm.group(1)}" if (oid == "12" or "over" in desc_l) else f"under_{lm.group(1)}"
                    if key in fair_sheet["first_half"]:
                        _check("1st Half - Over/Under", desc or key, fair_sheet["first_half"][key]["prob"], ov, mid, oid, spec)

            # Market 19 / 20: Home / Away Team Total Goals (requires directional anchor)
            elif mid in ("19", "20") and has_directional_anchor:
                lm = re.search(r"total=(\d+\.?\d*)", spec)
                if lm and lm.group(1) in ("0.5", "1.5", "2.5") and (oid == "12" or "over" in desc_l):
                    side = "home" if mid == "19" else "away"
                    t_key = f"{side}_over_{lm.group(1)}"
                    if t_key in fair_sheet["team_goals"]:
                        _check(f"{side.title()} Team Goals", f"Over {lm.group(1)}", fair_sheet["team_goals"][t_key]["prob"], ov, mid, oid, spec)

            # Market 10: Double Chance (requires directional anchor)
            elif mid == "10" and has_directional_anchor:
                dc_key = "1X" if (oid == "9" or "1x" in desc_l) else ("X2" if (oid == "11" or "x2" in desc_l) else ("12" if (oid == "10" or "12" in desc_l) else None))
                if dc_key:
                    _check("Double Chance", dc_key, fair_sheet["double_chance"][dc_key]["prob"], ov, mid, oid, spec)

            # Market 854 / 858: Home/Away or Over 2.5 (requires directional anchor)
            elif mid == "854" and has_directional_anchor and "total=2.5" in spec and (oid == "74" or desc_l == "yes"):
                _check("Home or Over 2.5", "Yes", fair_sheet["combos"]["home_or_over_2.5"]["prob"], ov, mid, oid, spec)
            elif mid == "858" and has_directional_anchor and "total=2.5" in spec and (oid == "74" or desc_l == "yes"):
                _check("Away or Over 2.5", "Yes", fair_sheet["combos"]["away_or_over_2.5"]["prob"], ov, mid, oid, spec)

            # Market 18: Alt Over/Under lines
            elif mid == "18":
                lm = re.search(r"total=(\d+\.?\d*)", spec)
                if lm and lm.group(1) in fair_sheet["over_under"]:
                    ou_entry = fair_sheet["over_under"][lm.group(1)]
                    if oid == "12" or "over" in desc_l:
                        _check("Over/Under", f"Over {lm.group(1)}", ou_entry["over_prob"], ov, mid, oid, spec)
                    elif oid == "13" or "under" in desc_l:
                        _check("Over/Under", f"Under {lm.group(1)}", ou_entry["under_prob"], ov, mid, oid, spec)

    opportunities.sort(key=lambda x: (-x["ev_pct"], -x["edge_pct"]))
    return opportunities


def score_selection_from_fair_sheet(
    fair_sheet: Optional[Dict[str, Any]],
    market_name: str,
    selection_name: str,
    specifier: str = "",
) -> Optional[float]:
    """
    Maps any standard SportyBet market/selection to its exact Dixon-Coles Fair Probability.
    Returns None if the market is outside the goals score-grid (e.g. cards, corners, goal kicks).
    """
    if not fair_sheet:
        return None
    m = (market_name or "").strip().lower()
    s = (selection_name or "").strip().lower()
    spec = (specifier or "").strip().lower()

    # 1st Half Over/Under
    if "1st half" in m or "first half" in m:
        lm = re.search(r"total=(\d+\.?\d*)", spec) or re.search(r"(\d+\.?\d*)", s)
        if lm and lm.group(1) in ("0.5", "1.5"):
            side = "over" if "over" in s else ("under" if "under" in s else "")
            if side and f"{side}_{lm.group(1)}" in fair_sheet.get("first_half", {}):
                return float(fair_sheet["first_half"][f"{side}_{lm.group(1)}"]["prob"])
        return None

    # Double Chance
    if "double chance" in m:
        if "1x" in s or "home or draw" in s:
            return float(fair_sheet["double_chance"]["1X"]["prob"])
        if "x2" in s or "draw or away" in s or "away or draw" in s:
            return float(fair_sheet["double_chance"]["X2"]["prob"])
        if "12" in s or "home or away" in s:
            return float(fair_sheet["double_chance"]["12"]["prob"])

    # Combos: Home/Away or Over 2.5
    if "or over 2.5" in m or "or over 2.5" in s:
        if "home" in m or "home" in s or "1" in s:
            return float(fair_sheet["combos"]["home_or_over_2.5"]["prob"])
        if "away" in m or "away" in s or "2" in s:
            return float(fair_sheet["combos"]["away_or_over_2.5"]["prob"])

    # BTTS / GG-NG
    if "gg/ng" in m or "both teams to score" in m or "btts" in m:
        if "yes" in s or s == "gg":
            return float(fair_sheet["btts"]["yes"]["prob"])
        if "no" in s or s == "ng":
            return float(fair_sheet["btts"]["no"]["prob"])

    # Team Total Goals
    if ("home" in m or "away" in m) and ("over/under" in m or "total" in m or "goals" in m):
        side = "home" if "home" in m else "away"
        lm = re.search(r"total=(\d+\.?\d*)", spec) or re.search(r"(\d+\.?\d*)", s)
        if lm and lm.group(1) in ("0.5", "1.5", "2.5") and "over" in s:
            key = f"{side}_over_{lm.group(1)}"
            if key in fair_sheet.get("team_goals", {}):
                return float(fair_sheet["team_goals"][key]["prob"])

    # Full-time Over/Under
    if "over/under" in m or "total goals" in m:
        if not any(bad in m for bad in ["corner", "card", "booking", "goal kick", "offside", "2nd half", "half"]):
            lm = re.search(r"total=(\d+\.?\d*)", spec) or re.search(r"(\d+\.?\d*)", s)
            if lm and lm.group(1) in fair_sheet.get("over_under", {}):
                ou_row = fair_sheet["over_under"][lm.group(1)]
                if "over" in s:
                    return float(ou_row["over_prob"])
                if "under" in s:
                    return float(ou_row["under_prob"])

    # 1X2
    if "1x2" in m or "match result" in m:
        if s in ("1", "home"):
            return float(fair_sheet["1x2"]["home"]["prob"])
        if s in ("x", "draw"):
            return float(fair_sheet["1x2"]["draw"]["prob"])
        if s in ("2", "away"):
            return float(fair_sheet["1x2"]["away"]["prob"])

    return None
