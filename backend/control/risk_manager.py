"""
TradeOS v7 — Phase 3: Risk Manager
Position sizing using ATR-based method.
Portfolio risk checks before any new entry.
"""
import sys
from pathlib import Path
from dataclasses import dataclass

sys.path.insert(0, str(Path(__file__).parent.parent))
# IMPORT FIX 26-Aug-2026 — this module has never successfully imported.
# get_config_float/get_config_int have never existed in config.py (the real
# names are cfg_float/cfg_int); the identical class of bug execution_engine.
# py's own July fix comment already documents for that file, but this one
# was never touched. Every call into check_portfolio_risk/
# calculate_position_size therefore raised ImportError, silently swallowed
# by telegram_bot.py::_handle_approval's own try/except — every Telegram
# order-approval attempt has been failing with "Approval processing error"
# rather than placing an order, live or otherwise. Found while wiring
# execution_engine.py::place_order() through order_manager.place() (Phase 2a
# of the swing framework evolution blueprint).
from config import get_supabase, cfg_float, cfg_int, TOTAL_CAPITAL, capital_for, logger


@dataclass
class PositionSizing:
    symbol:         str
    entry_price:    float
    stop_loss:      float
    risk_per_trade: float       # ₹ amount at risk
    quantity:       int
    invested_value: float
    position_pct:   float       # % of total capital
    r_multiple:     float
    sizing_method:  str


def calculate_position_size(
    symbol: str,
    entry_price: float,
    atr: float,
    atr_multiplier: float = 2.0,
    max_risk_pct: float = 1.5,
    framework: str = "SWING",
) -> PositionSizing:
    """
    ATR-based position sizing.
    Stop = entry - (atr_multiplier × ATR)
    Qty = (framework_capital × max_risk_pct%) / (entry - stop)

    Sizes against the framework's own allocated capital (capital_for(framework)),
    never against TOTAL_CAPITAL, so swing and intraday books can never spend
    each other's rupees.
    """
    capital = capital_for(framework)
    stop_loss   = round(entry_price - (atr * atr_multiplier), 2)
    risk_per_share = entry_price - stop_loss
    if risk_per_share <= 0:
        risk_per_share = entry_price * 0.03   # fallback: 3% stop

    max_risk_inr = capital * (max_risk_pct / 100)
    qty          = int(max_risk_inr / risk_per_share)
    qty          = max(1, qty)
    invested     = round(entry_price * qty, 2)
    pos_pct      = round(invested / capital * 100, 2)

    # Cap: no single position > 15% of capital
    if pos_pct > 15:
        qty      = int((capital * 0.15) / entry_price)
        invested = round(entry_price * qty, 2)
        pos_pct  = round(invested / capital * 100, 2)

    return PositionSizing(
        symbol         = symbol,
        entry_price    = entry_price,
        stop_loss      = stop_loss,
        risk_per_trade = round(risk_per_share * qty, 2),
        quantity       = qty,
        invested_value = invested,
        position_pct   = pos_pct,
        r_multiple     = round(atr_multiplier, 2),
        sizing_method  = "ATR",
    )


def check_portfolio_risk(new_symbol: str, new_sector: str, framework: str = "SWING") -> dict:
    """
    Run all portfolio risk checks before allowing a new position.
    Returns: {eligible: bool, reason: str, checks: dict}

    Sector concentration is measured against the framework's own allocated
    capital (capital_for(framework)), never against TOTAL_CAPITAL, so swing
    and intraday books each respect their own sleeve.
    """
    sb = get_supabase()

    # Load current open positions
    positions = sb.table("open_positions").select("symbol,sector,invested_value,current_value").execute().data
    regime    = sb.table("market_regime").select("regime").order("date", desc=True).limit(1).execute().data
    regime_str = regime[0]["regime"] if regime else "NEUTRAL"

    # Get config
    suffix_map = {"RISK ON": "risk_on", "NEUTRAL": "neutral", "RISK OFF": "risk_off"}
    suffix     = suffix_map.get(regime_str, "neutral")
    max_pos    = cfg_int(f"max_positions_{suffix}", 7)
    max_sector_pct = cfg_float("max_sector_concentration", 25.0)
    block_risk_off = sb.table("system_config").select("value").eq("key", "block_buys_risk_off").execute().data
    block_risk_off = (block_risk_off[0]["value"].lower() == "true") if block_risk_off else False

    checks = {}

    # 1. Max positions
    current_count = len(positions)
    checks["max_positions"] = {
        "pass":    current_count < max_pos,
        "current": current_count,
        "limit":   max_pos,
    }

    # 2. Sector concentration — measured against this framework's capital, not TOTAL_CAPITAL
    sector_invested = sum(
        float(p.get("invested_value") or 0)
        for p in positions
        if p.get("sector", "").lower() == (new_sector or "").lower()
    )
    total_invested  = sum(float(p.get("invested_value") or 0) for p in positions)
    fw_capital = capital_for(framework)
    sector_pct      = (sector_invested / fw_capital * 100) if fw_capital > 0 else 0
    checks["sector_concentration"] = {
        "pass":        sector_pct + (fw_capital * 0.10 / fw_capital * 100) <= max_sector_pct,
        "sector":      new_sector,
        "current_pct": round(sector_pct, 1),
        "limit_pct":   max_sector_pct,
    }

    # 3. Regime gate
    checks["regime"] = {
        "pass":    not (regime_str == "RISK OFF" and block_risk_off),
        "regime":  regime_str,
        "blocked": regime_str == "RISK OFF" and block_risk_off,
    }

    # 4. ASM/GSM check
    safety = sb.table("safety_lists").select("list_type,stage").eq("symbol", new_symbol).execute().data
    asm_blocked = any(r["list_type"] in ("ASM", "GSM") for r in safety)
    checks["safety"] = {
        "pass":     not asm_blocked,
        "asm_gsm":  asm_blocked,
        "fo_ban":   any(r["list_type"] == "FO_BAN" for r in safety),
    }

    all_pass = all(c["pass"] for c in checks.values())
    reason   = "All checks passed"
    if not all_pass:
        failed = [k for k, v in checks.items() if not v["pass"]]
        reason = f"Failed: {', '.join(failed)}"

    return {"eligible": all_pass, "reason": reason, "checks": checks, "regime": regime_str}
