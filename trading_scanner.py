#!/usr/bin/env python3
"""
NEXUS QUANTUM AI PRO – Python Scanner
Faithful port of "Algorithmic Confluence Engine" (Pine Script v5 by Oezkan1983)

Signal Logic:
  Engine Channel (EMA+StdDev) state change → raw signal
  + MTF Confluence (7 timeframes)
  + AI Score: DNA Pattern + Monte Carlo + Neural + Wyckoff + OFI + Resonance

Sends to: Nexus App webhook + Discord + Telegram
"""

import ccxt
import pandas as pd
import numpy as np
import requests
import time
import json
from datetime import datetime

# ============================================================
#  KONFIGURATION
# ============================================================

NEXUS_APP_URL    = "https://oezkanmutluer.pythonanywhere.com/webhook"
DISCORD_WEBHOOK  = "https://discord.com/api/webhooks/1492909631981486130/UAprTT0P5jRHmmcRWZfKAR8a3dmaFUOK42pA3pNMvI8ot3JeGLmanfj073Z28wVa02FN"
TELEGRAM_TOKEN   = "8675268678:AAEuIStoS09yO1YhwpYLSs1fETyWso-gYWg"
TELEGRAM_CHAT_ID = "8470970105"

EXCHANGE_NAME = "binance"

COINS = [
    "BTC/USDT", "ETH/USDT", "BNB/USDT", "SOL/USDT", "XRP/USDT",
    "ADA/USDT", "DOGE/USDT", "AVAX/USDT", "DOT/USDT", "MATIC/USDT",
    "LINK/USDT", "LTC/USDT", "UNI/USDT", "ATOM/USDT", "FIL/USDT",
    "APT/USDT", "ARB/USDT", "OP/USDT",  "INJ/USDT", "SUI/USDT",
    "NEAR/USDT", "FET/USDT", "WLD/USDT", "PEPE/USDT", "WIF/USDT",
    "RENDER/USDT", "TIA/USDT", "SEI/USDT", "PENDLE/USDT", "ENA/USDT",
]

# ── Engine Parameters (Pine Script defaults) ──────────────────────────────────
NEON_LEN  = 14    # Base Sensitivity
NEON_MULT = 2.0   # Channel Width

# ── TP/SL (Pine Script defaults: Percentage mode) ─────────────────────────────
TP1_PCT     = 1.0   # %
TP2_PCT     = 2.0   # %
TP3_PCT     = 3.0   # %
ATR_SL_MULT = 1.5   # Adaptive ATR Stop multiplier
HEBEL       = "10"  # Leverage for display

# ── Scanner settings ──────────────────────────────────────────────────────────
MAIN_TF       = "1h"   # Primary timeframe
SCAN_INTERVAL = 300    # Seconds between full scans

# MTF timeframes (matching Pine Script's 8 TFs)
MTF_FRAMES = ["1m", "5m", "15m", "30m", "1h", "4h", "1d"]

# Minimum signal quality score to send (0-100)
MIN_SCORE = 25

# How many bars back to look for a state change (1 = only last bar, 3 = more signals)
STATE_LOOKBACK = 3

# Don't resend same direction for same coin within this many hours
RESEND_COOLDOWN_H = 4

# Track last signal per coin {coin: {"dir": str, "time": float}}
last_signal: dict[str, dict] = {}

# ============================================================
#  CORE INDICATOR FUNCTIONS (Faithful Pine Script port)
# ============================================================

def hlcc4(df: pd.DataFrame) -> pd.Series:
    return (df['high'] + df['low'] + df['close'] + df['close']) / 4

def ema(series: pd.Series, length: int) -> pd.Series:
    return series.ewm(span=length, adjust=False).mean()

def stdev(series: pd.Series, length: int) -> pd.Series:
    # Pine Script ta.stdev uses population std (biased=true by default)
    return series.rolling(length).std(ddof=0)

def rsi(series: pd.Series, period: int = 14) -> pd.Series:
    d    = series.diff()
    gain = d.clip(lower=0).rolling(period).mean()
    loss = (-d.clip(upper=0)).rolling(period).mean()
    rs   = gain / loss.replace(0, np.nan)
    return 100 - (100 / (1 + rs))

def atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    tr = pd.concat([
        df['high'] - df['low'],
        (df['high'] - df['close'].shift()).abs(),
        (df['low']  - df['close'].shift()).abs(),
    ], axis=1).max(axis=1)
    return tr.rolling(period).mean()

def engine_channel(df: pd.DataFrame, length=14, mult=2.0):
    """EMA+StdDev channel — core of the Pine Script indicator"""
    src   = hlcc4(df)
    basis = ema(src, length)
    dev   = stdev(src, length) * mult
    return basis + dev, basis, basis - dev  # upper, basis, lower

def calc_t_s(df: pd.DataFrame, length=14, mult=2.0):
    """
    State machine from Pine Script Section 4 (Master Engine).
    t_s = 1  when high > upper AND close > basis
    t_s = -1 when low  < lower AND close < basis
    Otherwise keeps previous value (Pine: var int t_s = 0)
    """
    upper, basis, lower = engine_channel(df, length, mult)
    states = []
    current = 0
    for i in range(len(df)):
        u = upper.iloc[i]; lo = lower.iloc[i]; b = basis.iloc[i]
        h = df['high'].iloc[i]; l = df['low'].iloc[i]; c = df['close'].iloc[i]
        if pd.isna(u):
            states.append(current); continue
        if h > u and c > b:
            current = 1
        elif l < lo and c < b:
            current = -1
        states.append(current)
    ts = pd.Series(states, index=df.index)
    return ts, upper, basis, lower

def calc_f_pow(df, upper, lower) -> pd.Series:
    """Position of close within channel (0-100%) = Power"""
    rng = (upper - lower).replace(0, np.nan)
    return ((df['close'] - lower) / rng * 100).clip(0, 100)

def calc_rvol(df: pd.DataFrame, period: int = 20) -> float:
    vol_sma = df['volume'].rolling(period).mean()
    vol_ema = vol_sma.ewm(span=5, adjust=False).mean()
    rvol    = df['volume'] / vol_ema.replace(0, np.nan)
    return float(rvol.iloc[-1])

def calc_ofi(df: pd.DataFrame):
    """Order Flow Imbalance (Pine Script Section 4)"""
    rng = (df['high'] - df['low']).replace(0, np.nan)
    buy_press  = (df['close'] - df['low'])  / rng * df['volume']
    sell_press = (df['high'] - df['close']) / rng * df['volume']
    delta      = buy_press - sell_press
    sma20      = delta.rolling(20).mean()
    std20      = delta.rolling(20).std()
    zscore     = (delta - sma20) / std20.replace(0, np.nan)
    strength   = (50 + zscore * 15).clip(0, 100)
    return float(zscore.iloc[-1]) if not np.isnan(zscore.iloc[-1]) else 0.0, \
           float(strength.iloc[-1]) if not np.isnan(strength.iloc[-1]) else 50.0

def calc_cvd(df: pd.DataFrame):
    """Cumulative Volume Delta divergence"""
    rng     = (df['high'] - df['low']).replace(0, np.nan)
    buy_vol = df['volume'] * (df['close'] - df['low']) / rng
    cvd     = (buy_vol - (df['volume'] - buy_vol)).cumsum()
    bull_div = (df['close'] < df['close'].shift(5)) & (cvd > cvd.shift(5))
    bear_div = (df['close'] > df['close'].shift(5)) & (cvd < cvd.shift(5))
    return bool(bull_div.iloc[-1]), bool(bear_div.iloc[-1])

def calc_kalman(series: pd.Series, pn=0.05, mn=0.5) -> float:
    """Kalman Filter estimate (Pine Script Section 4)"""
    kf_est = float(series.iloc[0]); kf_err = 1.0
    for val in series:
        k      = (kf_err + pn) / ((kf_err + pn) + mn)
        kf_est = kf_est + k * (val - kf_est)
        kf_err = (1 - k) * (kf_err + pn)
    return kf_est

def calc_hurst(series: pd.Series, period: int = 20) -> float:
    """Simplified Hurst exponent (Pine Script: hurst_exp)"""
    vals = series.dropna().values[-period:]
    if len(vals) < period:
        return 0.5
    rng  = float(np.max(vals) - np.min(vals))
    std  = float(np.std(vals))
    if std == 0 or rng == 0:
        return 0.5
    h = np.log(rng / std) / np.log(period)
    return float(np.clip(h, 0.1, 0.9))

def calc_entropy(df: pd.DataFrame, period: int = 10) -> float:
    """Market Entropy (Pine Script Section 4)"""
    high_max = df['high'].rolling(period).max().iloc[-1]
    low_min  = df['low'].rolling(period).min().iloc[-1]
    rng      = high_max - low_min
    avg_move = df['close'].diff().abs().rolling(period).mean().iloc[-1]
    if rng == 0:
        return 50.0
    return float(min(100, (avg_move / rng) * 100))

def calc_vortex(df: pd.DataFrame, period: int = 14):
    """Vortex indicator (Pine Script Section 4)"""
    vm_plus  = (df['high'] - df['low'].shift()).abs().rolling(period).sum()
    vm_minus = (df['low']  - df['high'].shift()).abs().rolling(period).sum()
    tr_sum   = (atr(df, 1) * period).replace(0, np.nan)
    vp = vm_plus  / tr_sum
    vm = vm_minus / tr_sum
    vp_last = float(vp.iloc[-1]) if not np.isnan(vp.iloc[-1]) else 0
    vm_last = float(vm.iloc[-1]) if not np.isnan(vm.iloc[-1]) else 0
    vortex_bull = vp_last > vm_last and vp_last > 1.0
    vortex_bear = vm_last > vp_last and vm_last > 1.0
    return vortex_bull, vortex_bear

def calc_resonance(close: pd.Series):
    """Resonance Detector — SMA 8/21/55 alignment"""
    s8  = close.rolling(8).mean().iloc[-1]
    s21 = close.rolling(21).mean().iloc[-1]
    s55 = close.rolling(55).mean().iloc[-1]
    if any(pd.isna([s8, s21, s55])):
        return False, False, 0.0
    res_bull = s8 > s21 > s55
    res_bear = s8 < s21 < s55
    atr_ref  = close.diff().abs().rolling(14).mean().iloc[-1]
    if res_bull:
        strength = (s8 - s55) / max(atr_ref, 0.001) * 5
    elif res_bear:
        strength = (s55 - s8) / max(atr_ref, 0.001) * 5
    else:
        strength = 0.0
    return res_bull, res_bear, float(np.clip(strength, 0, 20))

def calc_institutional(df: pd.DataFrame, period: int = 20):
    """Diamond Buyer/Seller detection (Pine Script Section 4)"""
    vol_sma    = df['volume'].rolling(period).mean()
    body       = (df['close'] - df['open']).abs()
    body_ratio = body / (df['high'] - df['low']).replace(0, np.nan)
    db = bool((df['volume'] > vol_sma * 2).iloc[-1] and (df['close'] > df['open']).iloc[-1] and body_ratio.iloc[-1] > 0.7)
    ds = bool((df['volume'] > vol_sma * 2).iloc[-1] and (df['close'] < df['open']).iloc[-1] and body_ratio.iloc[-1] > 0.7)
    return db, ds

def calc_wyckoff(df: pd.DataFrame, period: int = 50):
    """Wyckoff Phase Detector (Pine Script Section 4)"""
    if len(df) < period:
        return "UNKNOWN", 0
    wy_high  = df['high'].rolling(period).max().iloc[-1]
    wy_low   = df['low'].rolling(period).min().iloc[-1]
    wy_range = wy_high - wy_low
    if wy_range == 0:
        return "CONSOLIDATION ↔️", 0
    wy_mid   = wy_low + wy_range * 0.5
    vol_avg  = df['volume'].rolling(period).mean().iloc[-1]
    vol_now  = df['volume'].rolling(5).mean().iloc[-1]
    hi_vol   = vol_now > vol_avg * 1.3
    lo_vol   = vol_now < vol_avg * 0.7
    price    = df['close'].iloc[-1]
    in_low   = price < wy_low  + wy_range * 0.25
    in_high  = price > wy_high - wy_range * 0.25
    in_mid   = wy_mid - wy_range * 0.15 <= price <= wy_mid + wy_range * 0.15
    n = min(20, len(df))
    x = np.arange(n)
    slope_p = float(np.polyfit(x, df['close'].iloc[-n:].values, 1)[0]) if n >= 4 else 0
    slope_v = float(np.polyfit(x, df['volume'].iloc[-n:].values, 1)[0]) if n >= 4 else 0
    p_up = slope_p > 0; p_dn = slope_p < 0; v_up = slope_v > 0
    low_bar = df['low'].iloc[-1]; high_bar = df['high'].iloc[-1]
    if   in_low  and hi_vol and not p_dn:              return "A: STOPPING ACTION 🛑", 1
    elif in_low  and lo_vol and not p_up:              return "B: ACCUMULATION 📦", 1
    elif in_low  and low_bar < wy_low*1.001 and price > wy_low and hi_vol: return "C: SPRING 🌱", 1
    elif in_mid  and p_up  and hi_vol:                 return "D: MARKUP 📈", 1
    elif p_up    and not in_low and not in_high:       return "E: BULL TREND ↗️", 1
    elif in_high and hi_vol and not p_up:              return "A: DISTRIBUTION TOP 🔴", -1
    elif in_high and lo_vol:                           return "B: DISTRIBUTION 📤", -1
    elif in_high and high_bar > wy_high*0.999 and price < wy_high and hi_vol: return "C: UPTHRUST ⬆️🚫", -1
    elif in_mid  and p_dn  and hi_vol:                 return "D: MARKDOWN 📉", -1
    elif p_dn    and not in_low and not in_high:       return "E: BEAR TREND ↘️", -1
    else:                                              return "CONSOLIDATION ↔️", 0

def calc_dna(close: pd.Series, atr_val: float) -> float:
    """DNA Pattern Composite (Pine Script Section 4)"""
    if len(close) < 32:
        return 50.0
    a = max(atr_val, 0.001)
    d1 = abs((close.iloc[-1] - close.iloc[-6])  - (close.iloc[-11] - close.iloc[-16])) / a * 20
    d2 = abs((close.iloc[-1] - close.iloc[-11]) - (close.iloc[-21] - close.iloc[-31])) / a * 15
    d3 = abs((close.iloc[-1] - close.iloc[-4])  - (close.iloc[-7]  - close.iloc[-10])) / a * 25
    dna1 = 100 - min(100, d1)
    dna2 = 100 - min(100, d2)
    dna3 = 100 - min(100, d3)
    return dna1 * 0.5 + dna2 * 0.3 + dna3 * 0.2

def calc_monte_carlo(close: pd.Series, period: int = 20) -> float:
    """Monte Carlo probability estimate (Pine Script Section 4)"""
    drift = close.diff().rolling(period).mean().iloc[-1]
    vola  = close.rolling(period).std().iloc[-1]
    if pd.isna(vola) or vola == 0:
        return 50.0
    mc = 50 + (drift / vola) * 20
    return float(np.clip(mc, 1, 99))

def calc_neural(df: pd.DataFrame) -> float:
    """
    Simplified LSTM-like neural score (Pine Script Section 4).
    Returns 0-1 where >0.5 = bullish.
    """
    close = df['close']
    x_rsi = float(rsi(close).iloc[-1]) / 100
    if np.isnan(x_rsi):
        x_rsi = 0.5
    atr_v = atr(df).iloc[-1]
    x_mom = float(np.clip(close.diff().iloc[-1] / max(atr_v, 0.001) * 0.2, -1, 1))
    inp   = np.clip(x_rsi * 0.4 + 0.5 * 0.4 + x_mom * 0.2, -20, 20)
    return float(1 / (1 + np.exp(-inp)))  # sigmoid

def mtf_direction(df_tf: pd.DataFrame | None, length=14, mult=2.0):
    """Get engine state for a single timeframe (for MTF confluence)"""
    if df_tf is None or len(df_tf) < length + 5:
        return 0, 50.0
    ts, upper, basis, lower = calc_t_s(df_tf, length, mult)
    pw = calc_f_pow(df_tf, upper, lower)
    return int(ts.iloc[-1]), float(pw.iloc[-1])

# ============================================================
#  SIGNAL ANALYSIS (matches Pine Script signal generation)
# ============================================================

def analyze(df: pd.DataFrame, mtf_data: dict, symbol: str) -> dict | None:
    if len(df) < 60:
        return None

    close = df['close']; high = df['high']; low = df['low']

    # ── Engine Channel + State Machine ───────────────────────
    ts_series, eng_upper, eng_basis, eng_lower = calc_t_s(df, NEON_LEN, NEON_MULT)
    f_pow_series = calc_f_pow(df, eng_upper, eng_lower)

    f_pow = float(f_pow_series.iloc[-1])
    coin  = symbol.replace("/USDT", "")

    # Raw signal: state change within last STATE_LOOKBACK bars
    raw_long = raw_short = False
    for i in range(-1, -(STATE_LOOKBACK + 1), -1):
        try:
            t_cur = int(ts_series.iloc[i])
            t_pre = int(ts_series.iloc[i - 1])
        except IndexError:
            break
        if t_cur == 1 and t_pre != 1:
            raw_long = True; break
        elif t_cur == -1 and t_pre != -1:
            raw_short = True; break

    t_now = int(ts_series.iloc[-1])

    if not raw_long and not raw_short:
        print(f"      ↳ {coin}: no state change in last {STATE_LOOKBACK} bars (t_s={t_now})")
        return None

    direction = "LONG" if raw_long else "SHORT"

    # Time-based cooldown: skip same direction within RESEND_COOLDOWN_H
    prev = last_signal.get(coin)
    if prev and prev["dir"] == direction:
        elapsed_h = (time.time() - prev["time"]) / 3600
        if elapsed_h < RESEND_COOLDOWN_H:
            print(f"      ↳ {coin}: cooldown ({elapsed_h:.1f}h < {RESEND_COOLDOWN_H}h, same {direction})")
            return None

    # ── Core indicators ───────────────────────────────────────
    rsi_series  = rsi(close); rsi_val = float(rsi_series.iloc[-1])
    atr_series  = atr(df);    atr_val = float(atr_series.iloc[-1])
    rvol_val    = calc_rvol(df)
    if np.isnan(rsi_val) or np.isnan(atr_val) or atr_val == 0:
        return None

    # ── OFI ───────────────────────────────────────────────────
    ofi_z, ofi_s = calc_ofi(df)
    ofi_bull = ofi_z > 1.0
    ofi_bear = ofi_z < -1.0

    # ── DNA + Monte Carlo + Neural ────────────────────────────
    dna    = calc_dna(close, atr_val)
    mc     = calc_monte_carlo(close)
    neural = calc_neural(df)

    # ── Kalman + Entry Quality ────────────────────────────────
    kf_val  = calc_kalman(close)
    price   = float(close.iloc[-1])
    eq      = float(np.clip(100 - (abs(price - kf_val) / max(atr_val, 0.001)) * 50, 0, 100))

    # ── Resonance ─────────────────────────────────────────────
    res_bull, res_bear, res_str = calc_resonance(close)

    # ── AI Precision (Pine Script formula) ───────────────────
    ai_prec = float(np.clip(dna*0.25 + mc*0.25 + neural*100*0.30 + res_str*5*0.20, 0, 100))
    hurst   = calc_hurst(close)
    if hurst > 0.6:
        ai_prec = min(100, ai_prec * 1.1)  # trending boost
    elif hurst < 0.4:
        ai_prec = max(0, ai_prec * 0.9)    # ranging penalty

    # ── Wyckoff ───────────────────────────────────────────────
    wy_phase, wy_bias = calc_wyckoff(df)

    # ── Win Probability (Pine Script formula) ─────────────────
    wp = ai_prec*0.30 + ofi_s*0.20 + eq*0.20 + dna*0.15 + mc*0.15
    if   wy_bias == 1  and t_now == 1:  wp = min(99, wp * 1.1)
    elif wy_bias == -1 and t_now == -1: wp = min(99, wp * 1.1)
    elif wy_bias != 0  and wy_bias != t_now: wp = wp * 0.85
    wp = float(np.clip(wp, 1, 99))

    # ── Signal Quality Score (Pine Script: signal_quality) ────
    score = float(np.clip(eq*0.25 + ai_prec*0.35 + dna*0.15 + mc*0.15 + ofi_s*0.10, 0, 100))

    if score < MIN_SCORE:
        print(f"      ↳ {coin}: score too low ({score:.0f} < {MIN_SCORE})")
        return None

    # ── MTF Confluence ────────────────────────────────────────
    prem_l = prem_s = total = 0
    for tf_name, df_tf in mtf_data.items():
        t, _ = mtf_direction(df_tf, NEON_LEN, NEON_MULT)
        total += 1
        if t == 1:  prem_l += 1
        elif t == -1: prem_s += 1

    mtf_long  = (prem_l / total * 100) if total > 0 else 0
    mtf_short = (prem_s / total * 100) if total > 0 else 0
    mtf_conf  = mtf_long if direction == "LONG" else mtf_short

    # ── Institutional + Nuke + Super ─────────────────────────
    d_buyer, d_seller = calc_institutional(df)
    nuke  = (ai_prec >= 85 and t_now == 1  and d_buyer)  or \
            (ai_prec <= 15 and t_now == -1 and d_seller)
    super_sig = (mtf_long  >= 75 and f_pow <= 40 and t_now == 1) or \
                (mtf_short >= 75 and f_pow >= 60 and t_now == -1)

    # Tier label (for Discord display)
    if nuke:                     tier = "NUKE 💥"
    elif super_sig:              tier = "PREMIUM 💎"
    elif score >= 75:            tier = "S-TIER ⭐"
    elif score >= 60:            tier = "A-TIER ✅"
    elif score >= 45:            tier = "B-TIER ⚠️"
    else:                        tier = "C-TIER"

    # Additional signals for context
    vortex_bull, vortex_bear = calc_vortex(df)
    cvd_bd, cvd_sd           = calc_cvd(df)
    entropy_val              = calc_entropy(df)
    is_trending              = hurst > 0.6

    # ── TP/SL Calculation ─────────────────────────────────────
    # Adaptive ATR SL (Pine Script default: adaptive_sl=true, atr_sl_mult=1.5)
    # Percentage TPs (Pine Script default: tp1=1%, tp2=2%, tp3=3%)
    if direction == "LONG":
        sl_p = price - atr_val * ATR_SL_MULT
        tp1  = price * (1 + TP1_PCT / 100)
        tp2  = price * (1 + TP2_PCT / 100)
        tp3  = price * (1 + TP3_PCT / 100)
    else:
        sl_p = price + atr_val * ATR_SL_MULT
        tp1  = price * (1 - TP1_PCT / 100)
        tp2  = price * (1 - TP2_PCT / 100)
        tp3  = price * (1 - TP3_PCT / 100)

    # ── Build reasons list ────────────────────────────────────
    reasons = [f"Engine Channel → {direction} (t_s state change)"]
    if nuke:
        reasons.append(f"💥 NUKE: Neural={ai_prec:.0f}% + {'💎 Inst. Buyer' if d_buyer else '💎 Inst. Seller'}")
    if super_sig:
        reasons.append(f"💎 PREMIUM: MTF={mtf_conf:.0f}% alignment")
    if d_buyer and direction == "LONG":
        reasons.append("💎 Institutional Buyer (High Volume + Bull Body)")
    if d_seller and direction == "SHORT":
        reasons.append("💎 Institutional Seller (High Volume + Bear Body)")
    if (res_bull and direction == "LONG") or (res_bear and direction == "SHORT"):
        reasons.append(f"📡 Resonance: SMA 8/21/55 aligned {direction}")
    if (vortex_bull and direction == "LONG") or (vortex_bear and direction == "SHORT"):
        reasons.append(f"🌪️ Vortex Impulse: {direction}")
    if (ofi_bull and direction == "LONG") or (ofi_bear and direction == "SHORT"):
        reasons.append(f"📊 OFI: Order Flow {direction} (Z={ofi_z:.2f})")
    if (wy_bias == 1 and direction == "LONG") or (wy_bias == -1 and direction == "SHORT"):
        reasons.append(f"🏛️ Wyckoff: {wy_phase}")
    if (cvd_bd and direction == "LONG") or (cvd_sd and direction == "SHORT"):
        reasons.append("🔄 CVD Divergence confirms signal")
    if is_trending:
        reasons.append(f"🌀 Trending market (Hurst={hurst:.2f})")
    if mtf_conf >= 50:
        reasons.append(f"⏱️ MTF Confluence: {mtf_conf:.0f}% of TFs agree")

    return {
        "symbol":    symbol,
        "direction": direction,
        "price":     price,
        "sl":        sl_p,
        "tp1":       tp1,
        "tp2":       tp2,
        "tp3":       tp3,
        "rsi":       rsi_val,
        "score":     int(score),
        "health":    int(min(100, ai_prec)),
        "mentor":    int(wp),
        "atr":       atr_val,
        "tier":      tier,
        "mtf_conf":  mtf_conf,
        "wy_phase":  wy_phase,
        "wy_bias":   wy_bias,
        "ofi_z":     ofi_z,
        "neural":    neural * 100,
        "ai_prec":   ai_prec,
        "win_prob":  wp,
        "rvol":      rvol_val,
        "f_pow":     f_pow,
        "hurst":     hurst,
        "entropy":   entropy_val,
        "nuke":      nuke,
        "super":     super_sig,
        "reasons":   reasons,
    }

# ============================================================
#  SEND FUNCTIONS
# ============================================================

def send_nexus_app(sig: dict):
    """Send to Nexus App webhook — same format as TradingView Pine Script"""
    coin = sig["symbol"].replace("/USDT", "")
    def fmt(v): return f"{v:.6f}".rstrip('0').rstrip('.')
    payload = {
        "ticker":   f"BINANCE:{coin}USDT",
        "action":   "",
        "info":     sig["direction"],
        "preis":    fmt(sig["price"]),
        "sl":       fmt(sig["sl"]),
        "tp1":      fmt(sig["tp1"]),
        "tp2":      fmt(sig["tp2"]),
        "tp3":      fmt(sig["tp3"]),
        "score":    str(sig["score"]),
        "health":   str(sig["health"]),
        "hebel":    HEBEL,
        "mentor":   str(sig["mentor"]),
        "rsi":      str(int(sig["rsi"])),
        "rem_time": "",
    }
    try:
        r = requests.post(NEXUS_APP_URL, json=payload, timeout=10)
        ok = r.status_code == 200
        print(f"    {'✅' if ok else '⚠️'} Nexus App: {r.status_code}")
    except Exception as e:
        print(f"    ❌ Nexus App: {e}")


def send_discord(sig: dict):
    """Send rich embed to Discord"""
    d     = sig["direction"]
    coin  = sig["symbol"].replace("/USDT", "")
    emoji = "🟢" if d == "LONG" else "🔴"
    color = 0x00E676 if d == "LONG" else 0xFF1744
    icon  = "▲ LONG" if d == "LONG" else "▼ SHORT"
    reasons_txt = "\n".join(f"• {r}" for r in sig["reasons"])

    def fmt(v): return f"{v:.4f}"

    tier_icon = {"NUKE 💥": "💥", "PREMIUM 💎": "💎", "S-TIER ⭐": "⭐",
                 "A-TIER ✅": "✅", "B-TIER ⚠️": "⚠️"}.get(sig["tier"], "")

    embed = {
        "title":       f"{emoji} {icon}  –  {coin}/USDT  {tier_icon}",
        "color":       color,
        "description": f"**{sig['tier']}** | Signal Quality: {sig['score']}/100\n\n{reasons_txt}",
        "fields": [
            {"name": "💰 Entry",         "value": f"`${fmt(sig['price'])}`",           "inline": True},
            {"name": "🛑 Stop Loss",     "value": f"`${fmt(sig['sl'])}`",              "inline": True},
            {"name": "📊 RSI",           "value": f"`{sig['rsi']:.1f}`",               "inline": True},
            {"name": "🎯 TP1 (1%)",      "value": f"`${fmt(sig['tp1'])}`",             "inline": True},
            {"name": "🎯 TP2 (2%)",      "value": f"`${fmt(sig['tp2'])}`",             "inline": True},
            {"name": "🎯 TP3 (3%)",      "value": f"`${fmt(sig['tp3'])}`",             "inline": True},
            {"name": "🤖 Neural AI",     "value": f"`{sig['neural']:.1f}%`",           "inline": True},
            {"name": "🎯 Win-Prob",      "value": f"`{sig['win_prob']:.1f}%`",         "inline": True},
            {"name": "⏱️ MTF",           "value": f"`{sig['mtf_conf']:.0f}%`",         "inline": True},
            {"name": "💚 Health",        "value": f"`{sig['health']}%`",               "inline": True},
            {"name": "📦 RVOL",          "value": f"`{sig['rvol']:.2f}x`",             "inline": True},
            {"name": "🏛️ Wyckoff",       "value": f"`{sig['wy_phase'][:20]}`",         "inline": True},
        ],
        "footer": {
            "text": f"NEXUS QAI v3 | ACD Matrix | @Oezkan1983 · {datetime.now().strftime('%d.%m.%Y %H:%M')}"
        },
    }
    try:
        r = requests.post(DISCORD_WEBHOOK, json={"embeds": [embed]}, timeout=10)
        ok = r.status_code in (200, 204)
        print(f"    {'✅' if ok else '⚠️'} Discord: {r.status_code}")
    except Exception as e:
        print(f"    ❌ Discord: {e}")


def send_telegram(sig: dict):
    """Send Telegram alert"""
    d     = sig["direction"]
    coin  = sig["symbol"].replace("/USDT", "")
    emoji = "🟢" if d == "LONG" else "🔴"
    def fmt(v): return f"{v:.4f}"
    reasons_txt = "\n".join(f"• {r}" for r in sig["reasons"])

    text = (
        f"{emoji} <b>NEXUS QAI: {coin} {d}</b> {sig['tier']}\n"
        f"━━━━━━━━━━━━━━━━\n"
        f"💰 Entry: <code>${fmt(sig['price'])}</code>\n"
        f"🛡 SL: <code>${fmt(sig['sl'])}</code>\n"
        f"🎯 TP1: <code>${fmt(sig['tp1'])}</code>\n"
        f"🎯 TP2: <code>${fmt(sig['tp2'])}</code>\n"
        f"🎯 TP3: <code>${fmt(sig['tp3'])}</code>\n"
        f"━━━━━━━━━━━━━━━━\n"
        f"📊 Score: {sig['score']}/100 | Health: {sig['health']}%\n"
        f"🤖 Neural: {sig['neural']:.1f}% | Win-Prob: {sig['win_prob']:.1f}%\n"
        f"⏱️ MTF: {sig['mtf_conf']:.0f}% | RSI: {sig['rsi']:.1f} | Lev: {HEBEL}x\n"
        f"🏛️ Wyckoff: {sig['wy_phase']}\n"
        f"━━━━━━━━━━━━━━━━\n"
        f"{reasons_txt}\n"
        f"🤖 <i>ACD Matrix v2.4 | @Oezkan1983</i>"
    )
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    try:
        r = requests.post(url, json={
            "chat_id": TELEGRAM_CHAT_ID, "text": text,
            "parse_mode": "HTML", "disable_web_page_preview": True
        }, timeout=5)
        ok = r.json().get("ok")
        print(f"    {'✅' if ok else '⚠️'} Telegram")
    except Exception as e:
        print(f"    ❌ Telegram: {e}")

# ============================================================
#  DATA FETCHING
# ============================================================

def fetch(exchange, symbol: str, timeframe: str, limit: int = 200) -> pd.DataFrame | None:
    try:
        raw = exchange.fetch_ohlcv(symbol, timeframe, limit=limit)
        if not raw or len(raw) < 30:
            return None
        df = pd.DataFrame(raw, columns=["timestamp","open","high","low","close","volume"])
        df["timestamp"] = pd.to_datetime(df["timestamp"], unit="ms")
        df.set_index("timestamp", inplace=True)
        return df
    except Exception as e:
        print(f"    ⚠️ fetch {symbol} {timeframe}: {e}")
        return None

# ============================================================
#  MAIN SCAN LOOP
# ============================================================

def run_scan(exchange):
    now = datetime.now().strftime("%d.%m.%Y %H:%M:%S")
    print(f"\n{'═'*60}")
    print(f"  ⚡ NEXUS QAI Scanner  |  {now}")
    print(f"  Engine: EMA+StdDev({NEON_LEN},{NEON_MULT}) | TF: {MAIN_TF} | Coins: {len(COINS)}")
    print(f"  MTF Frames: {', '.join(MTF_FRAMES)}")
    print(f"{'═'*60}")

    signals = []

    for symbol in COINS:
        coin = symbol.replace("/USDT", "")

        # ── Fetch main timeframe ─────────────────────────────
        df_main = fetch(exchange, symbol, MAIN_TF, limit=200)
        if df_main is None or len(df_main) < 60:
            print(f"  ⬛ {coin:12s} No data")
            time.sleep(0.2)
            continue

        # ── Fetch MTF data ────────────────────────────────────
        mtf_data = {}
        for tf in MTF_FRAMES:
            if tf != MAIN_TF:  # skip duplicate
                mtf_data[tf] = fetch(exchange, symbol, tf, limit=80)
                time.sleep(0.1)
        mtf_data[MAIN_TF] = df_main

        # ── Analyze ───────────────────────────────────────────
        sig = analyze(df_main, mtf_data, symbol)

        rsi_now = float(rsi(df_main['close']).iloc[-1])
        ts_now  = int(calc_t_s(df_main, NEON_LEN, NEON_MULT)[0].iloc[-1])
        ts_str  = "▲" if ts_now == 1 else ("▼" if ts_now == -1 else "–")

        if sig:
            print(f"  {'🟢' if sig['direction']=='LONG' else '🔴'} SIGNAL  {coin:10s} "
                  f"{sig['direction']:5s} | Score={sig['score']:3d} | "
                  f"WinProb={sig['win_prob']:.0f}% | MTF={sig['mtf_conf']:.0f}% | "
                  f"RSI={rsi_now:.0f} | {sig['tier']}")
            signals.append(sig)
            last_signal[coin] = {"dir": sig["direction"], "time": time.time()}

            # Send to all channels
            send_nexus_app(sig);  time.sleep(0.3)
            send_discord(sig);    time.sleep(0.3)
            send_telegram(sig);   time.sleep(0.5)
        else:
            print(f"  ⬜ No signal  {coin:10s} "
                  f"t_s={ts_str} | RSI={rsi_now:.0f}")

        time.sleep(0.4)  # Binance rate limit

    print(f"\n{'─'*60}")
    print(f"  Scan complete: {len(signals)} signal(s)")
    if signals:
        for s in signals:
            c = s['symbol'].replace('/USDT', '')
            print(f"    → {s['direction']:5s} {c:10s} Score={s['score']} WinProb={s['win_prob']:.0f}%")
    print(f"  Next scan in {SCAN_INTERVAL}s ({SCAN_INTERVAL//60} min)\n")


def send_startup_test():
    """Send a test message to Discord and Telegram so you know they work."""
    ts = datetime.now().strftime("%d.%m.%Y %H:%M:%S")
    msg = f"⚡ NEXUS QAI Scanner gestartet – {ts}\nScanne {len(COINS)} Coins alle {SCAN_INTERVAL//60} Min auf {MAIN_TF}\nMin. Score: {MIN_SCORE} | State-Lookback: {STATE_LOOKBACK} Bars"

    # Discord
    try:
        r = requests.post(DISCORD_WEBHOOK, json={"content": msg}, timeout=10)
        print(f"  Discord Startup: {'✅' if r.status_code in (200,204) else f'⚠️ {r.status_code} {r.text[:80]}'}")
    except Exception as e:
        print(f"  Discord Startup: ❌ {e}")

    # Telegram
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
        r = requests.post(url, json={"chat_id": TELEGRAM_CHAT_ID, "text": msg}, timeout=5)
        ok = r.json().get("ok")
        print(f"  Telegram Startup: {'✅' if ok else f'⚠️ {r.text[:80]}'}")
    except Exception as e:
        print(f"  Telegram Startup: ❌ {e}")


def main():
    print("═" * 60)
    print("  NEXUS QUANTUM AI PRO – Python Scanner")
    print("  Port of: Algorithmic Confluence Engine by @Oezkan1983")
    print("  Sends to: Nexus App + Discord + Telegram")
    print("═" * 60)
    print(f"\n  Exchange:  {EXCHANGE_NAME.upper()}")
    print(f"  Timeframe: {MAIN_TF}  |  MTF: {', '.join(MTF_FRAMES)}")
    print(f"  Coins:     {len(COINS)}")
    print(f"  Interval:  every {SCAN_INTERVAL}s")
    print(f"  Min Score: {MIN_SCORE}  |  Lookback: {STATE_LOOKBACK} bars")
    print(f"\n  STRG+C zum Beenden\n")

    exchange = getattr(ccxt, EXCHANGE_NAME)({"enableRateLimit": True})
    try:
        exchange.load_markets()
        print(f"  ✅ Connected: {exchange.name}\n")
    except Exception as e:
        print(f"  ❌ Connection failed: {e}"); return

    print("  Sende Startup-Test an Discord & Telegram...")
    send_startup_test()
    print()

    scan_count = 0
    while True:
        try:
            scan_count += 1
            print(f"  Scan #{scan_count}")
            run_scan(exchange)
            time.sleep(SCAN_INTERVAL)
        except KeyboardInterrupt:
            print("\n  Scanner stopped. 👋"); break
        except ccxt.NetworkError as e:
            print(f"\n  ⚠️ Network error: {e}\n  Retry in 30s...")
            time.sleep(30)
        except Exception as e:
            print(f"\n  ❌ Error: {e}\n  Retry in 60s...")
            time.sleep(60)


if __name__ == "__main__":
    main()
