"""
StatIQ On-Demand 1st Half Over 0.5 Goals Builder
================================================
Dedicated, isolated ticket builder for 1st Half Over 0.5 Goals (SportyBet Market 68, total=0.5).
Does NOT modify or interfere with the core 5-Gate Pick Engine or Elite Rollover Engine.

Presets:
  - SAFE_5:      Target ~5.0 odds (typically 5-6 highest-ranked legs)
  - VALUE_10:    Target ~10.0 odds (typically 8-9 highest-ranked legs)
  - LONGSHOT_15: Target 12-15 legs (~30-75+ odds)
  - CUSTOM:      Custom target_odds or target_games
"""

import asyncio
import datetime
import logging
import math
import random
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from app.adapters.bookmaker_adapter import SportyBetAdapter
from app.integrations.sportybet.client import SportyBetClient
from app.models.market_implied_poisson import (
    build_fair_price_sheet,
    extract_liquid_lines_from_sportybet,
    solve_market_lambdas,
)
from app.predictions.live_calculator import calculate_matchiq_probabilities
from app.services.sportybet_ingestion import SportyBetIngestionService

logger = logging.getLogger("statiq.first_half_builder")


# ── 1H Over 0.5 League Tier Classification ──────────────────────────────────

TIER_1_1H_LEAGUES = [
    # English pyramid & early knockout cups (proven high 1H goal rate)
    ("ENGLAND", "NATIONAL LEAGUE"),
    ("ENGLAND", "NATIONAL LEAGUE NORTH"),
    ("ENGLAND", "NATIONAL LEAGUE SOUTH"),
    ("ENGLAND", "CHAMPIONSHIP"),
    ("ENGLAND", "LEAGUE ONE"),
    ("ENGLAND", "LEAGUE TWO"),
    ("ENGLAND", "PREMIER LEAGUE"),
    ("ENGLAND", "FA CUP"),
    ("ENGLAND", "EFL CUP"),
    # Netherlands (consistently top global 1H Over 0.5 leagues)
    ("NETHERLANDS", "EERSTE DIVISIE"),
    ("NETHERLANDS", "TWEEDE DIVISIE"),
    ("NETHERLANDS", "EREDIVISIE"),
    ("NETHERLANDS", "KNVB"),
]

TIER_2_1H_LEAGUES = [
    ("GERMANY", "BUNDESLIGA"),
    ("GERMANY", "2. BUNDESLIGA"),
    ("GERMANY", "3. LIGA"),
    ("GERMANY", "REGIONALLIGA"),
    ("GERMANY", "DFB POKAL"),
    ("NORWAY", "ELITESERIEN"),
    ("NORWAY", "OBOS"),
    ("NORWAY", "1. DIVISION"),
    ("ICELAND", "BESTA"),
    ("ICELAND", "URVALSDEILD"),
    ("ICELAND", "1. DEILD"),
    ("SCOTLAND", "PREMIERSHIP"),
    ("SCOTLAND", "CHAMPIONSHIP"),
    ("SCOTLAND", "LEAGUE ONE"),
    ("SCOTLAND", "LEAGUE TWO"),
    ("SWITZERLAND", "SUPER LEAGUE"),
    ("SWITZERLAND", "CHALLENGE LEAGUE"),
    ("DENMARK", "SUPERLIGA"),
    ("AUSTRIA", "BUNDESLIGA"),
    ("AUSTRIA", "2. LIGA"),
    ("BELGIUM", "PRO LEAGUE"),
    ("BELGIUM", "FIRST DIVISION A"),
    ("SWEDEN", "ALLSVENSKAN"),
    ("SWEDEN", "SUPERETTAN"),
    ("AUSTRALIA", "A-LEAGUE"),
    ("TURKEY", "SUPER LIG"),
    ("TURKEY", "SÜPER LIG"),
    ("EUROPE", "CHAMPIONS LEAGUE"),
    ("EUROPE", "EUROPA LEAGUE"),
    ("EUROPE", "CONFERENCE LEAGUE"),
]

# Leagues with historically cagey / low 1H goal rates (excluded by default)
LOW_1H_BLOCKLIST = [
    ("ARGENTINA", "LIGA PROFESIONAL"),
    ("ARGENTINA", "PRIMERA NACIONAL"),
    ("ARGENTINA", "PRIMERA"),
    ("GREECE", "SUPER LEAGUE"),
    ("ITALY", "SERIE B"),
    ("SPAIN", "LALIGA 2"),
    ("SPAIN", "LA LIGA 2"),
    ("SPAIN", "SEGUNDA"),
    ("SPAIN", "HYPERMOTION"),
    ("FRANCE", "LIGUE 2"),
    ("IRAN", ""),
    ("EGYPT", ""),
    ("ALGERIA", ""),
    ("MOROCCO", ""),
    ("TUNISIA", ""),
]

HARD_REJECT_TOKENS = [
    "srl", "simulated reality", "simulated", "e-football", "esoccer", "efootball",
    "club friendly", "club friendlies",
    "women", "femenino", "feminin", "damen", "frauen", "vrouwen", "ladies", "kvinner",
    "u17", "u18", "u19", "u20", "u21", "u23", "youth", "primavera", "amateur",
]

PRESET_CONFIGS = {
    "SAFE_5": {
        "label": "1H Over 0.5 · Safe 5 Odds",
        "target_mode": "ODDS",
        "target_odds": 5.0,
        "target_games": 6,
        "min_legs": 4,
        "max_legs": 6,
        "min_odds": 1.24,
        "max_odds": 1.40,
        "recommended_stake_pct": 3.0,
    },
    "VALUE_10": {
        "label": "1H Over 0.5 · Value 10 Odds",
        "target_mode": "ODDS",
        "target_odds": 10.0,
        "target_games": 9,
        "min_legs": 7,
        "max_legs": 9,
        "min_odds": 1.24,
        "max_odds": 1.42,
        "recommended_stake_pct": 2.0,
    },
    "LONGSHOT_15": {
        "label": "1H Over 0.5 · 15-Game Long Shot",
        "target_mode": "GAMES",
        "target_odds": 65.0,
        "target_games": 15,
        "min_legs": 12,
        "max_legs": 15,
        "min_odds": 1.20,
        "max_odds": 1.46,
        "recommended_stake_pct": 0.5,
    },
}


def classify_1h_league(comp_name: str, country_name: str) -> Tuple[int, str, bool]:
    """
    Classifies a fixture's competition for 1st Half Over 0.5 suitability.
    Returns (score, tier_label, is_blocked).
    """
    comp_l = (comp_name or "").strip().lower()
    comp_u = comp_l.upper()
    country_u = (country_name or "").strip().upper()

    if any(tok in comp_l for tok in HARD_REJECT_TOKENS):
        return (0, "BLOCKED", True)

    for blk_country, blk_comp in LOW_1H_BLOCKLIST:
        country_ok = (not blk_country) or (blk_country in country_u) or (blk_country in comp_u)
        comp_ok = (not blk_comp) or (blk_comp in comp_u)
        if country_ok and comp_ok:
            return (0, "LOW_1H_BLOCKED", True)

    for t1_country, t1_comp in TIER_1_1H_LEAGUES:
        if t1_comp in comp_u and (t1_country in country_u or country_u in ("", "UK", "GREAT BRITAIN", "UNITED KINGDOM") or t1_comp in ("EERSTE DIVISIE", "TWEEDE DIVISIE", "EREDIVISIE", "FA CUP", "NATIONAL LEAGUE NORTH", "NATIONAL LEAGUE SOUTH")):
            # Prevent non-English "Premier League" from getting England Tier 1 boost
            if t1_comp == "PREMIER LEAGUE" and country_u not in ("", "ENGLAND", "UK", "GREAT BRITAIN", "UNITED KINGDOM"):
                continue
            return (100, "TIER_1_1H_ELITE", False)

    for t2_country, t2_comp in TIER_2_1H_LEAGUES:
        if t2_comp in comp_u and (t2_country in country_u or country_u == "" or t2_country == "EUROPE"):
            return (80, "TIER_2_1H_STRONG", False)

    return (50, "TIER_3_STANDARD", False)


def _extract_1h_over_05_from_markets(raw_markets: Any) -> Optional[Dict[str, Any]]:
    """
    Extracts exact active SportyBet Market 68 (1st Half - Over/Under, total=0.5) Over 0.5 outcome.
    Returns dict with odds, market_id, outcome_id, specifier, market_name, selection_name, or None.
    """
    if not raw_markets:
        return None
    if isinstance(raw_markets, dict):
        markets_iter = list(raw_markets.values())
    elif isinstance(raw_markets, list):
        markets_iter = raw_markets
    else:
        return None

    for m in markets_iter:
        if not isinstance(m, dict):
            continue
        # Active status check when present (SportyBet status 0 = active)
        m_status = m.get("status")
        if m_status is not None and str(m_status) not in ("0", "ACTIVE", "active"):
            continue

        m_id = str(m.get("market_id") or m.get("id") or "").strip()
        m_desc = str(m.get("market_name") or m.get("desc") or m.get("name") or "").strip()
        m_desc_l = m_desc.lower()
        spec = str(m.get("specifier") or "").strip()

        is_1h_ou = (m_id == "68") or (
            ("1st half" in m_desc_l or "first half" in m_desc_l)
            and ("over/under" in m_desc_l or "total" in m_desc_l)
            and not any(bad in m_desc_l for bad in ["corner", "card", "booking", "home", "away", "team", "exact", "combo", "&"])
        )
        if not is_1h_ou:
            continue

        # Must be the 0.5 line
        line_match = re.search(r"total=(\d+\.?\d*)", spec) or re.search(r"(\d+\.?\d*)", m_desc_l)
        line_val = line_match.group(1) if line_match else ""
        if line_val not in ("0.5", "0.50"):
            continue

        outcomes = m.get("outcomes") or []
        if isinstance(outcomes, dict):
            outcomes = list(outcomes.values())

        for oc in outcomes:
            if not isinstance(oc, dict):
                continue
            if oc.get("isActive") is not None and int(oc.get("isActive")) != 1:
                continue
            o_id = str(oc.get("outcome_id") or oc.get("id") or "").strip()
            o_desc = str(oc.get("selection_name") or oc.get("desc") or oc.get("label") or "").strip()
            o_desc_l = o_desc.lower()

            if "over" in o_desc_l or o_id == "12":
                try:
                    odds_val = float(oc.get("odds") or oc.get("oddsValue") or 0.0)
                except (TypeError, ValueError):
                    odds_val = 0.0
                if odds_val >= 1.05:
                    return {
                        "odds": round(odds_val, 2),
                        "market_id": m_id or "68",
                        "outcome_id": o_id or "12",
                        "specifier": spec or "total=0.5",
                        "market_name": "1st Half - Over/Under",
                        "selection_name": "Over 0.5",
                    }
    return None


def _estimate_ft_over25_odds(ev: Dict[str, Any]) -> Optional[float]:
    """Pulls FT Over 2.5 odds if present on the event as a real-time goal-expectancy signal."""
    ou_lines = ev.get("over_under_lines") or []
    for line in ou_lines:
        if str(line.get("line")) == "2.5" and line.get("over"):
            try:
                return float(line["over"])
            except (TypeError, ValueError):
                pass
    return None


def _filter_by_date_window(fixtures: List[Dict[str, Any]], date_window: str) -> List[Dict[str, Any]]:
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    win = (date_window or "TODAY").upper()
    if win in ("ALL", "NEXT_7D"):
        max_dt = now_utc + datetime.timedelta(days=7)
    elif win == "WEEKEND":
        max_dt = now_utc + datetime.timedelta(days=4)
    elif win == "NEXT_24H":
        max_dt = now_utc + datetime.timedelta(hours=24)
    else:  # TODAY
        max_dt = now_utc + datetime.timedelta(hours=20)

    min_dt = now_utc + datetime.timedelta(minutes=20)
    filtered = []
    for ev in fixtures:
        start_ms = ev.get("start_time_ms") or 0
        if start_ms:
            ev_dt = datetime.datetime.fromtimestamp(start_ms / 1000.0, tz=datetime.timezone.utc)
        else:
            ko = ev.get("kickoff_datetime") or ev.get("start_time")
            if not ko:
                continue
            try:
                ev_dt = datetime.datetime.fromisoformat(str(ko).replace("Z", "+00:00"))
                if ev_dt.tzinfo is None:
                    ev_dt = ev_dt.replace(tzinfo=datetime.timezone.utc)
            except Exception:
                continue

        if min_dt <= ev_dt <= max_dt:
            filtered.append(ev)
    return filtered


class FirstHalfOver05Builder:
    """
    On-demand 1st Half Over 0.5 Goals scanner & accumulator builder.
    """

    @classmethod
    async def build_ticket(
        cls,
        preset: str = "SAFE_5",
        target_odds: Optional[float] = None,
        target_games: Optional[int] = None,
        target_mode: Optional[str] = None,
        date_window: str = "TODAY",
        english_only: bool = False,
        min_odds: Optional[float] = None,
        max_odds: Optional[float] = None,
        reshuffle_seed: Optional[int] = None,
        generate_code: bool = True,
    ) -> Dict[str, Any]:
        t0 = time.time()
        preset_key = (preset or "SAFE_5").upper()
        cfg = dict(PRESET_CONFIGS.get(preset_key, PRESET_CONFIGS["SAFE_5"]))

        # Allow custom overrides on top of preset
        if target_mode:
            cfg["target_mode"] = target_mode.upper()
        if target_odds is not None and target_odds > 1.2:
            cfg["target_odds"] = float(target_odds)
            needed_legs = min(18, max(2, int(math.ceil(math.log(float(target_odds)) / math.log(1.24)))))
            cfg["max_legs"] = max(cfg["max_legs"], needed_legs)
            if not target_mode and preset_key == "CUSTOM":
                cfg["target_mode"] = "ODDS"
        if target_games is not None and target_games >= 1:
            cfg["target_games"] = int(target_games)
            cfg["max_legs"] = max(int(target_games), cfg["max_legs"])
            if not target_mode and preset_key == "CUSTOM":
                cfg["target_mode"] = "GAMES"
        if min_odds is not None:
            cfg["min_odds"] = float(min_odds)
        if max_odds is not None:
            cfg["max_odds"] = float(max_odds)

        # 1. Pull live upcoming SportyBet fixtures
        try:
            all_fixtures = await asyncio.to_thread(
                SportyBetIngestionService.fetch_upcoming_fixtures, 0, False
            )
        except Exception as e:
            logger.error(f"[1HBuilder] Failed to fetch SportyBet fixtures: {e}")
            return {"status": "ERROR", "message": f"Failed to fetch live SportyBet fixtures: {e}"}

        if not all_fixtures:
            return {"status": "NO_FIXTURES", "message": "No live upcoming SportyBet fixtures available right now."}

        windowed = _filter_by_date_window(all_fixtures, date_window)
        if not windowed and date_window.upper() == "TODAY":
            # Graceful fallback to NEXT_24H if late at night
            windowed = _filter_by_date_window(all_fixtures, "NEXT_24H")

        # 2. Pre-filter & rank by 1H League Tier
        pre_candidates: List[Tuple[int, str, Dict[str, Any]]] = []
        for ev in windowed:
            comp = str(ev.get("competition") or ev.get("tournament_name") or "")
            country = str(ev.get("country") or ev.get("category_name") or "")
            score, tier_label, blocked = classify_1h_league(comp, country)
            if blocked:
                continue
            if english_only and "ENGLAND" not in country.upper() and "ENGLAND" not in comp.upper() and "FA CUP" not in comp.upper():
                continue
            pre_candidates.append((score, tier_label, ev))

        if not pre_candidates:
            return {
                "status": "NO_FIXTURES",
                "message": "No eligible high-1H-goal fixtures found in the selected window. Try NEXT_24H or WEEKEND, or turn off England-only.",
            }

        # Sort highest 1H league tier first, then highest FT goal expectancy (lowest O2.5 odds)
        pre_candidates.sort(
            key=lambda x: (
                -x[0],
                _estimate_ft_over25_odds(x[2]) or 2.05,
                x[2].get("start_time_ms") or 0,
            )
        )

        # Cap deep detail lookups so response stays fast (~3-5s)
        max_inspect = 55 if cfg["target_games"] >= 12 else 36
        inspect_pool = pre_candidates[:max_inspect]

        # 3. Extract real Market 68 (1st Half Over 0.5) odds — fetch event details concurrently only if missing
        import os
        client = SportyBetClient(region="ng", timeout=4.0)
        sem = asyncio.Semaphore(6 if os.name != "nt" else 14)

        async def _resolve_1h_market(item: Tuple[int, str, Dict[str, Any]]) -> Optional[Dict[str, Any]]:
            league_score, tier_label, ev = item
            ev_id = str(ev.get("event_id") or ev.get("eventId") or "").strip()
            if not ev_id:
                return None

            raw_m = ev.get("markets")
            m68 = _extract_1h_over_05_from_markets(raw_m)
            if not m68:
                async with sem:
                    details = await client.fetch_event_details(ev_id)
                if details:
                    raw_m = details.get("markets") or details.get("market") or []
                    m68 = _extract_1h_over_05_from_markets(raw_m)

            if not m68:
                return None

            odds_val = m68["odds"]
            # Keep a wide outer bound here; strict sweet spot applied during selection
            if odds_val < 1.15 or odds_val > 1.55:
                return None

            home = str(ev.get("home_team") or "Home")
            away = str(ev.get("away_team") or "Away")
            comp = str(ev.get("competition") or ev.get("tournament_name") or "Football")
            country = str(ev.get("country") or ev.get("category_name") or "")

            # 4. Compute 1H Over 0.5 probability via Market-Implied Dixon-Coles (lam_H, lam_A)
            #    blended with live_calculator (falls back smoothly if liquid lines absent)
            probs = calculate_matchiq_probabilities(home, away)
            league_pace = 1.04 if league_score >= 100 else (1.02 if league_score >= 80 else 0.99)
            liquid = extract_liquid_lines_from_sportybet(raw_m, ev_summary=ev)
            if liquid["odds_1x2"] or liquid["ou_odds"] or liquid["spread_odds"]:
                solved = solve_market_lambdas(
                    odds_1x2=liquid["odds_1x2"],
                    ou_odds=liquid["ou_odds"],
                    spread_odds=liquid["spread_odds"],
                    rho=-0.08,
                )
                sheet = build_fair_price_sheet(
                    solved["lambda_home"] * league_pace,
                    solved["lambda_away"] * league_pace,
                    rho=-0.08,
                )
                mi_1h_prob = float(sheet["first_half"]["over_0.5"]["prob"])
                calc_ht_prob = float(probs.get("ai_prob_ht_over_0_5") or (mi_1h_prob * 100.0)) / 100.0
                model_1h_prob = round(min(0.89, max(0.55, 0.75 * mi_1h_prob + 0.25 * calc_ht_prob)), 4)
            else:
                exp_h = float(probs.get("expected_home_goals") or 1.40)
                exp_a = float(probs.get("expected_away_goals") or 1.20)
                lam_total = exp_h + exp_a
                ft_o25 = _estimate_ft_over25_odds(ev)
                if ft_o25 and ft_o25 > 1.05:
                    market_lam = max(1.9, min(3.7, 2.65 + (1.85 - ft_o25) * 1.1))
                    lam_total = 0.55 * market_lam + 0.45 * lam_total
                lam_1h = lam_total * 0.455 * league_pace
                poisson_1h_prob = 1.0 - math.exp(-lam_1h)
                calc_ht_prob = float(probs.get("ai_prob_ht_over_0_5") or (poisson_1h_prob * 100.0)) / 100.0
                model_1h_prob = round(min(0.89, max(0.55, 0.65 * poisson_1h_prob + 0.35 * calc_ht_prob)), 4)

            implied_prob = round(1.0 / odds_val, 4)
            edge = round(model_1h_prob - implied_prob, 4)

            # Sweet-spot bonus (1.24 - 1.40 is the golden zone; >1.44 risks 0-0 trap)
            in_sweet_spot = cfg["min_odds"] <= odds_val <= cfg["max_odds"]
            sweet_bonus = 12.0 if in_sweet_spot else (-8.0 if odds_val > 1.44 else -3.0)

            composite_score = round(
                (league_score * 0.40)
                + (model_1h_prob * 100.0 * 0.55)
                + (edge * 100.0 * 0.60)
                + sweet_bonus,
                2,
            )

            return {
                "fixture_id": str(ev.get("game_id") or ev.get("fixture_id") or ev_id),
                "event_id": ev_id,
                "provider_event_id": ev_id,
                "game_id": str(ev.get("game_id") or ev_id),
                "home_team": home,
                "away_team": away,
                "competition": comp,
                "country": country,
                "kickoff_datetime": ev.get("kickoff_datetime") or ev.get("start_time"),
                "start_time_ms": ev.get("start_time_ms") or 0,
                "market_name": m68["market_name"],
                "selection_name": m68["selection_name"],
                "market_id": m68["market_id"],
                "outcome_id": m68["outcome_id"],
                "specifier": m68["specifier"],
                "odds": odds_val,
                "estimated_odds": odds_val,
                "model_probability": model_1h_prob,
                "implied_probability": implied_prob,
                "value_edge": edge,
                "league_1h_tier": tier_label,
                "league_1h_score": league_score,
                "in_sweet_spot": in_sweet_spot,
                "composite_score": composite_score,
                "confidence_tier": "ELITE" if model_1h_prob >= 0.77 and league_score >= 80 else ("HIGH" if model_1h_prob >= 0.72 else "MEDIUM"),
                "tactical_reason": f"{tier_label.replace('_', ' ')} · 1H O0.5 Model {int(model_1h_prob*100)}% vs Market {int(implied_prob*100)}% (@{odds_val:.2f})",
            }

        try:
            resolved_raw = await asyncio.gather(*[_resolve_1h_market(item) for item in inspect_pool])
        finally:
            await client.close()

        candidates = [c for c in resolved_raw if c is not None]
        if not candidates:
            return {
                "status": "NO_FIXTURES",
                "message": "No active SportyBet 1st Half Over 0.5 markets found for the current window. Try NEXT_24H or WEEKEND.",
            }

        # Sort by composite score descending; optional controlled reshuffle among top pool
        candidates.sort(key=lambda c: (-c["composite_score"], -c["model_probability"]))
        if reshuffle_seed is not None and len(candidates) > 6:
            rng = random.Random(int(reshuffle_seed))
            top_window = min(len(candidates), max(12, cfg["max_legs"] * 2))
            head = candidates[:top_window]
            rng.shuffle(head)
            # Re-bias toward higher scores after light shuffle
            head.sort(key=lambda c: -(c["composite_score"] + rng.uniform(-6.0, 6.0)))
            candidates = head + candidates[top_window:]

        # Prefer sweet-spot odds first, then fallback to outer odds band if needed
        sweet = [c for c in candidates if c["in_sweet_spot"]]
        outer = [c for c in candidates if not c["in_sweet_spot"]]
        ordered_pool = sweet + outer

        # 5. Assemble the ticket to hit target_odds or target_games
        selected: List[Dict[str, Any]] = []
        acc_odds = 1.0
        target_m = cfg["target_mode"]
        t_odds = float(cfg["target_odds"])
        t_games = int(cfg["target_games"])
        max_legs = int(cfg["max_legs"])

        for cand in ordered_pool:
            if target_m == "GAMES":
                if len(selected) >= t_games:
                    break
            else:  # ODDS mode
                if acc_odds >= t_odds * 0.94 or len(selected) >= max_legs:
                    break
            selected.append(cand)
            acc_odds *= cand["odds"]

        # 6. Generate live SportyBet booking code (same adapter as main Ticket Builder)
        booking_code = None
        share_url = None
        final_legs = selected
        if generate_code and selected:
            try:
                adapter = SportyBetAdapter()
                code_res = await asyncio.to_thread(adapter.generate_booking_code, selected, "ng")
                if code_res.get("status") == "SUCCESS" and code_res.get("booking_code"):
                    booking_code = code_res.get("booking_code")
                    share_url = code_res.get("load_url") or f"https://www.sportybet.com/ng/?shareCode={booking_code}"
                    if code_res.get("booked_selections"):
                        final_legs = code_res["booked_selections"]
            except Exception as e:
                logger.warning(f"[1HBuilder] Booking code generation note: {e}")

        # Recompute final accumulated odds & combined probability
        final_acc = 1.0
        comb_prob = 1.0
        for leg in final_legs:
            final_acc *= float(leg.get("odds") or leg.get("estimated_odds") or 1.30)
            comb_prob *= float(leg.get("model_probability") or 0.74)

        final_acc = round(final_acc, 2)
        comb_prob = round(comb_prob, 4)
        elapsed_ms = int((time.time() - t0) * 1000)

        tier_counts: Dict[str, int] = {}
        for leg in final_legs:
            lt = leg.get("league_1h_tier") or "TIER_3_STANDARD"
            tier_counts[lt] = tier_counts.get(lt, 0) + 1

        ticket_obj = {
            "ticket_index": 1,
            "title": f"{cfg['label']} ({len(final_legs)} Legs)",
            "mode": "FIRST_HALF_OVER_05",
            "preset": preset_key,
            "target_mode": target_m,
            "target_odds": t_odds,
            "target_games": len(final_legs),
            "accumulated_odds": final_acc,
            "combined_probability": comb_prob,
            "correlation_adjusted_probability": round(comb_prob * 0.96, 4),
            "confidence_tier": "HIGH" if len(final_legs) <= 6 else ("MEDIUM" if len(final_legs) <= 9 else "LONGSHOT"),
            "recommended_stake_pct": cfg["recommended_stake_pct"],
            "approved_legs": final_legs,
            "selections": final_legs,
            "rejected_picks": [],
            "total_evaluated": len(candidates),
            "decision_audit_summary": (
                f"1H Over 0.5 Scanner evaluated {len(candidates)} live SportyBet Market-68 fixtures "
                f"in {elapsed_ms}ms and selected {len(final_legs)} top-ranked legs @ {final_acc}x."
            ),
            "league_tier_breakdown": tier_counts,
            "booking_code": booking_code,
            "share_url": share_url,
            "date_window": date_window,
            "english_only": english_only,
            "notice": (
                f"Found {len(final_legs)} qualifying 1H Over 0.5 fixtures (target: {t_games})."
                if (target_m == "GAMES" and len(final_legs) < t_games)
                else None
            ),
        }

        return {
            "status": "SUCCESS",
            "num_tickets": 1,
            "ticket": ticket_obj,
            "portfolio_tickets": [ticket_obj],
            "elapsed_ms": elapsed_ms,
        }

    @classmethod
    async def build_portfolio(
        cls,
        targets: Optional[List[float]] = None,
        date_window: str = "TODAY",
        english_only: bool = False,
        reshuffle_seed: Optional[int] = None,
        generate_code: bool = True,
    ) -> Dict[str, Any]:
        """
        Builds multiple ZERO-OVERLAP 1st Half Over 0.5 slips in one pass (e.g., [5.0, 10.0, 50.0]).
        Highest-ranked games go to the lowest-odds (core) slip first; no event_id is reused across slips.
        """
        t0 = time.time()
        target_list = sorted([float(x) for x in (targets or [5.0, 10.0, 50.0]) if float(x) >= 1.5])
        if not target_list:
            target_list = [5.0, 10.0, 50.0]

        try:
            all_fixtures = await asyncio.to_thread(
                SportyBetIngestionService.fetch_upcoming_fixtures, 0, False
            )
        except Exception as e:
            return {"status": "ERROR", "message": f"Failed to fetch live SportyBet fixtures: {e}"}

        if not all_fixtures:
            return {"status": "NO_FIXTURES", "message": "No live upcoming SportyBet fixtures available right now."}

        windowed = _filter_by_date_window(all_fixtures, date_window)
        # Auto-expand to NEXT_24H -> WEEKEND if too few fixtures for a multi-slip zero-overlap portfolio
        total_est_legs = sum(min(16, max(2, int(math.ceil(math.log(t) / math.log(1.30))))) for t in target_list)
        used_window = date_window
        if len(windowed) < total_est_legs + 10 and date_window.upper() == "TODAY":
            windowed = _filter_by_date_window(all_fixtures, "NEXT_24H")
            used_window = "NEXT_24H"
        if len(windowed) < total_est_legs + 10 and used_window in ("TODAY", "NEXT_24H"):
            windowed = _filter_by_date_window(all_fixtures, "WEEKEND")
            used_window = "WEEKEND"

        pre_candidates: List[Tuple[int, str, Dict[str, Any]]] = []
        for ev in windowed:
            comp = str(ev.get("competition") or ev.get("tournament_name") or "")
            country = str(ev.get("country") or ev.get("category_name") or "")
            score, tier_label, blocked = classify_1h_league(comp, country)
            if blocked:
                continue
            if english_only and "ENGLAND" not in country.upper() and "ENGLAND" not in comp.upper() and "FA CUP" not in comp.upper():
                continue
            pre_candidates.append((score, tier_label, ev))

        if not pre_candidates:
            return {"status": "NO_FIXTURES", "message": "No eligible high-1H-goal fixtures found."}

        pre_candidates.sort(
            key=lambda x: (
                -x[0],
                _estimate_ft_over25_odds(x[2]) or 2.05,
                x[2].get("start_time_ms") or 0,
            )
        )

        # Inspect enough fixtures to supply zero-overlap legs across all requested slips
        max_inspect = min(len(pre_candidates), max(65, total_est_legs * 2 + 15))
        inspect_pool = pre_candidates[:max_inspect]

        import os
        client = SportyBetClient(region="ng", timeout=4.0)
        sem = asyncio.Semaphore(6 if os.name != "nt" else 16)

        async def _resolve_one(item: Tuple[int, str, Dict[str, Any]]) -> Optional[Dict[str, Any]]:
            league_score, tier_label, ev = item
            ev_id = str(ev.get("event_id") or ev.get("eventId") or "").strip()
            if not ev_id:
                return None
            m68 = _extract_1h_over_05_from_markets(ev.get("markets"))
            if not m68:
                async with sem:
                    details = await client.fetch_event_details(ev_id)
                if details:
                    raw_m = details.get("markets") or details.get("market") or []
                    m68 = _extract_1h_over_05_from_markets(raw_m)
            if not m68:
                return None

            odds_val = m68["odds"]
            if odds_val < 1.16 or odds_val > 1.52:
                return None

            home = str(ev.get("home_team") or "Home")
            away = str(ev.get("away_team") or "Away")
            comp = str(ev.get("competition") or ev.get("tournament_name") or "Football")
            country = str(ev.get("country") or ev.get("category_name") or "")

            probs = calculate_matchiq_probabilities(home, away)
            exp_h = float(probs.get("expected_home_goals") or 1.40)
            exp_a = float(probs.get("expected_away_goals") or 1.20)
            lam_total = exp_h + exp_a
            ft_o25 = _estimate_ft_over25_odds(ev)
            if ft_o25 and ft_o25 > 1.05:
                market_lam = max(1.9, min(3.7, 2.65 + (1.85 - ft_o25) * 1.1))
                lam_total = 0.55 * market_lam + 0.45 * lam_total

            league_pace = 1.06 if league_score >= 100 else (1.03 if league_score >= 80 else 0.99)
            lam_1h = lam_total * 0.455 * league_pace
            poisson_1h_prob = 1.0 - math.exp(-lam_1h)
            calc_ht_prob = float(probs.get("ai_prob_ht_over_0_5") or (poisson_1h_prob * 100.0)) / 100.0
            model_1h_prob = round(min(0.89, max(0.55, 0.65 * poisson_1h_prob + 0.35 * calc_ht_prob)), 4)
            implied_prob = round(1.0 / odds_val, 4)
            edge = round(model_1h_prob - implied_prob, 4)
            in_sweet_spot = 1.24 <= odds_val <= 1.42
            sweet_bonus = 12.0 if in_sweet_spot else (-8.0 if odds_val > 1.44 else -3.0)
            composite_score = round((league_score * 0.40) + (model_1h_prob * 100.0 * 0.55) + (edge * 100.0 * 0.60) + sweet_bonus, 2)

            return {
                "fixture_id": str(ev.get("game_id") or ev.get("fixture_id") or ev_id),
                "event_id": ev_id,
                "provider_event_id": ev_id,
                "game_id": str(ev.get("game_id") or ev_id),
                "home_team": home,
                "away_team": away,
                "competition": comp,
                "country": country,
                "kickoff_datetime": ev.get("kickoff_datetime") or ev.get("start_time"),
                "start_time_ms": ev.get("start_time_ms") or 0,
                "market_name": m68["market_name"],
                "selection_name": m68["selection_name"],
                "market_id": m68["market_id"],
                "outcome_id": m68["outcome_id"],
                "specifier": m68["specifier"],
                "odds": odds_val,
                "estimated_odds": odds_val,
                "model_probability": model_1h_prob,
                "implied_probability": implied_prob,
                "value_edge": edge,
                "league_1h_tier": tier_label,
                "league_1h_score": league_score,
                "in_sweet_spot": in_sweet_spot,
                "composite_score": composite_score,
                "confidence_tier": "ELITE" if model_1h_prob >= 0.77 and league_score >= 80 else ("HIGH" if model_1h_prob >= 0.72 else "MEDIUM"),
                "tactical_reason": f"{tier_label.replace('_', ' ')} · 1H O0.5 Model {int(model_1h_prob*100)}% (@{odds_val:.2f})",
            }

        try:
            resolved_raw = await asyncio.gather(*[_resolve_one(item) for item in inspect_pool])
        finally:
            await client.close()

        candidates = [c for c in resolved_raw if c is not None]
        if not candidates:
            return {"status": "NO_FIXTURES", "message": "No active SportyBet 1st Half Over 0.5 markets found."}

        candidates.sort(key=lambda c: (-c["composite_score"], -c["model_probability"]))
        if reshuffle_seed is not None and len(candidates) > 6:
            rng = random.Random(int(reshuffle_seed))
            candidates.sort(key=lambda c: -(c["composite_score"] + rng.uniform(-5.0, 5.0)))

        sweet = [c for c in candidates if c["in_sweet_spot"]]
        outer = [c for c in candidates if not c["in_sweet_spot"]]
        pool = sweet + outer

        used_event_ids = set()
        raw_slips: List[Tuple[float, List[Dict[str, Any]]]] = []

        for t_odds in target_list:
            max_legs = min(18, max(2, int(math.ceil(math.log(t_odds) / math.log(1.22)))))
            slip_legs: List[Dict[str, Any]] = []
            acc = 1.0
            for cand in pool:
                if cand["event_id"] in used_event_ids:
                    continue
                if acc >= t_odds * 0.94 or len(slip_legs) >= max_legs:
                    break
                slip_legs.append(cand)
                used_event_ids.add(cand["event_id"])
                acc *= cand["odds"]
            raw_slips.append((t_odds, slip_legs))

        # Generate SportyBet booking codes concurrently for each slip
        async def _book_slip(idx_and_slip: Tuple[int, Tuple[float, List[Dict[str, Any]]]]) -> Dict[str, Any]:
            idx, (t_odds, legs) = idx_and_slip
            booking_code = None
            share_url = None
            final_legs = legs
            if generate_code and legs:
                try:
                    adapter = SportyBetAdapter()
                    code_res = await asyncio.to_thread(adapter.generate_booking_code, legs, "ng")
                    if code_res.get("status") == "SUCCESS" and code_res.get("booking_code"):
                        booking_code = code_res.get("booking_code")
                        share_url = code_res.get("load_url") or f"https://www.sportybet.com/ng/?shareCode={booking_code}"
                        if code_res.get("booked_selections"):
                            final_legs = code_res["booked_selections"]
                except Exception as e:
                    logger.warning(f"[1HBuilder] Portfolio booking code note (slip {idx+1}): {e}")

            final_acc = 1.0
            comb_prob = 1.0
            for leg in final_legs:
                final_acc *= float(leg.get("odds") or leg.get("estimated_odds") or 1.30)
                comb_prob *= float(leg.get("model_probability") or 0.74)

            return {
                "ticket_index": idx + 1,
                "title": f"1H Over 0.5 · {int(t_odds) if t_odds == int(t_odds) else t_odds}x Target ({len(final_legs)} Legs)",
                "mode": "FIRST_HALF_OVER_05",
                "target_odds": t_odds,
                "accumulated_odds": round(final_acc, 2),
                "combined_probability": round(comb_prob, 4),
                "approved_legs": final_legs,
                "selections": final_legs,
                "booking_code": booking_code,
                "share_url": share_url,
                "date_window": used_window,
            }

        tickets = await asyncio.gather(*[_book_slip((i, s)) for i, s in enumerate(raw_slips)])
        elapsed_ms = int((time.time() - t0) * 1000)

        return {
            "status": "SUCCESS",
            "num_tickets": len(tickets),
            "zero_overlap": True,
            "total_unique_matches": len(used_event_ids),
            "total_evaluated": len(candidates),
            "date_window": used_window,
            "portfolio_tickets": tickets,
            "ticket": tickets[0] if tickets else None,
            "elapsed_ms": elapsed_ms,
        }
