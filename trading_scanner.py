#!/usr/bin/env python3
"""
NEXUS PRO – Lokaler Signal-Scanner
Ersatz für TradingView Premium Alerts.
Schickt Signale direkt an deine Nexus-App UND an Discord.
"""

import ccxt
import pandas as pd
import numpy as np
import requests
import time
import json
from datetime import datetime

# ============================================================
#  KONFIGURATION – hier anpassen!
# ============================================================

# Deine Nexus-App URL (PythonAnywhere)
NEXUS_APP_URL = "https://oezkanmutluer.pythonanywhere.com/webhook"

# Discord Webhook (direkt, falls App down ist)
DISCORD_WEBHOOK_URL = "https://discord.com/api/webhooks/1492909631981486130/UAprTT0P5jRHmmcRWZfKAR8a3dmaFUOK42pA3pNMvI8ot3JeGLmanfj073Z28wVa02FN"

# Telegram (aus deiner App)
TELEGRAM_TOKEN   = "8675268678:AAEuIStoS09yO1YhwpYLSs1fETyWso-gYWg"
TELEGRAM_CHAT_ID = "8470970105"

# Exchange
EXCHANGE_NAME = "binance"

# Coins zum Scannen
COINS = [
    "BTC/USDT", "ETH/USDT", "BNB/USDT", "SOL/USDT", "XRP/USDT",
    "ADA/USDT", "DOGE/USDT", "AVAX/USDT", "DOT/USDT", "MATIC/USDT",
    "LINK/USDT", "LTC/USDT", "UNI/USDT", "ATOM/USDT", "FIL/USDT",
    "APT/USDT", "ARB/USDT", "OP/USDT",  "INJ/USDT", "SUI/USDT",
    "NEAR/USDT", "FET/USDT", "WLD/USDT", "PEPE/USDT", "WIF/USDT",
    "RENDER/USDT", "TIA/USDT", "SEI/USDT", "PENDLE/USDT", "ENA/USDT",
]

TIMEFRAME     = "1h"    # Haupt-Zeitrahmen: 15m, 30m, 1h, 4h
TF_TREND      = "4h"    # Trend-Bestätigung (höherer Zeitrahmen)
SCAN_INTERVAL = 300     # Sekunden zwischen Scans (300 = 5 Min)
HEBEL         = "10"    # Standard-Hebel für Signale

RSI_PERIOD    = 14
RSI_OVERSOLD  = 35
RSI_OVERBOUGHT = 65

EMA_FAST  = 9
EMA_SLOW  = 21
EMA_TREND = 50

MACD_FAST   = 12
MACD_SLOW   = 26
MACD_SIGNAL = 9

BB_PERIOD = 20
BB_STD    = 2.0

MIN_SCORE = 55   # Mindest-Score für ein Signal (0-100)

# ============================================================
#  INDIKATOR-FUNKTIONEN
# ============================================================

def calc_rsi(series: pd.Series, period: int = 14) -> pd.Series:
    delta = series.diff()
    gain  = delta.clip(lower=0).rolling(period).mean()
    loss  = (-delta.clip(upper=0)).rolling(period).mean()
    rs    = gain / loss.replace(0, np.nan)
    return 100 - (100 / (1 + rs))

def calc_ema(series: pd.Series, period: int) -> pd.Series:
    return series.ewm(span=period, adjust=False).mean()

def calc_macd(series: pd.Series, fast=12, slow=26, signal=9):
    ml = calc_ema(series, fast) - calc_ema(series, slow)
    sl = calc_ema(ml, signal)
    return ml, sl, ml - sl

def calc_bb(series: pd.Series, period=20, mult=2.0):
    mid = series.rolling(period).mean()
    std = series.rolling(period).std()
    return mid + mult * std, mid, mid - mult * std

def calc_atr(high: pd.Series, low: pd.Series, close: pd.Series, period=14) -> pd.Series:
    tr = pd.concat([
        high - low,
        (high - close.shift()).abs(),
        (low  - close.shift()).abs(),
    ], axis=1).max(axis=1)
    return tr.rolling(period).mean()

def calc_stoch_rsi(series: pd.Series, rsi_period=14, stoch_period=14):
    rsi = calc_rsi(series, rsi_period)
    min_rsi = rsi.rolling(stoch_period).min()
    max_rsi = rsi.rolling(stoch_period).max()
    stoch = (rsi - min_rsi) / (max_rsi - min_rsi).replace(0, np.nan) * 100
    k = stoch.rolling(3).mean()
    d = k.rolling(3).mean()
    return k, d

# ============================================================
#  SIGNAL-ANALYSE
# ============================================================

def analyze(df: pd.DataFrame, df_trend: pd.DataFrame, symbol: str) -> dict | None:
    close = df["close"]
    high  = df["high"]
    low   = df["low"]

    rsi_val              = calc_rsi(close, RSI_PERIOD)
    ema_f                = calc_ema(close, EMA_FAST)
    ema_s                = calc_ema(close, EMA_SLOW)
    ema_t                = calc_ema(close, EMA_TREND)
    macd_l, macd_s, hist = calc_macd(close, MACD_FAST, MACD_SLOW, MACD_SIGNAL)
    bbu, _, bbl          = calc_bb(close, BB_PERIOD, BB_STD)
    atr_val              = calc_atr(high, low, close)
    stoch_k, stoch_d     = calc_stoch_rsi(close)

    # Trend-Zeitrahmen (4h)
    trend_dir = 0
    if df_trend is not None and len(df_trend) >= 50:
        t_ema_f = calc_ema(df_trend["close"], EMA_FAST).iloc[-1]
        t_ema_s = calc_ema(df_trend["close"], EMA_SLOW).iloc[-1]
        trend_dir = 1 if t_ema_f > t_ema_s else -1

    # Letzte Werte
    r     = rsi_val.iloc[-1]
    r_prev= rsi_val.iloc[-2]
    ef    = ema_f.iloc[-1]; ef_p = ema_f.iloc[-2]
    es    = ema_s.iloc[-1]; es_p = ema_s.iloc[-2]
    et    = ema_t.iloc[-1]
    ml    = macd_l.iloc[-1]; ml_p = macd_l.iloc[-2]
    ms    = macd_s.iloc[-1]; ms_p = macd_s.iloc[-2]
    hi    = hist.iloc[-1];   hi_p = hist.iloc[-2]
    bbu_v = bbu.iloc[-1]
    bbl_v = bbl.iloc[-1]
    price = close.iloc[-1]
    a     = atr_val.iloc[-1]
    sk    = stoch_k.iloc[-1]; sk_p = stoch_k.iloc[-2]
    sd    = stoch_d.iloc[-1]

    reasons_long  = []
    reasons_short = []
    score_long    = 0
    score_short   = 0

    # ── RSI ──────────────────────────────────────────────────
    if r < RSI_OVERSOLD:
        reasons_long.append(f"RSI Oversold ({r:.1f})"); score_long += 15
    if r > RSI_OVERBOUGHT:
        reasons_short.append(f"RSI Overbought ({r:.1f})"); score_short += 15

    # RSI Crossover (Momentum-Umkehr)
    if r_prev < RSI_OVERSOLD and r >= RSI_OVERSOLD:
        reasons_long.append(f"RSI Exit Oversold ({r:.1f})"); score_long += 20
    if r_prev > RSI_OVERBOUGHT and r <= RSI_OVERBOUGHT:
        reasons_short.append(f"RSI Exit Overbought ({r:.1f})"); score_short += 20

    # ── EMA ──────────────────────────────────────────────────
    if ef > es and price > et:
        reasons_long.append("EMA Stack Bullish"); score_long += 10
    if ef < es and price < et:
        reasons_short.append("EMA Stack Bearish"); score_short += 10

    # Golden/Death Cross
    if ef_p <= es_p and ef > es:
        reasons_long.append(f"EMA {EMA_FAST}/{EMA_SLOW} Golden Cross"); score_long += 20
    if ef_p >= es_p and ef < es:
        reasons_short.append(f"EMA {EMA_FAST}/{EMA_SLOW} Death Cross"); score_short += 20

    # ── MACD ─────────────────────────────────────────────────
    if ml_p <= ms_p and ml > ms:
        reasons_long.append("MACD Bull Cross"); score_long += 15
    if ml_p >= ms_p and ml < ms:
        reasons_short.append("MACD Bear Cross"); score_short += 15

    if hi > 0 and hi_p <= 0:
        reasons_long.append("MACD Hist Turn +"); score_long += 10
    if hi < 0 and hi_p >= 0:
        reasons_short.append("MACD Hist Turn -"); score_short += 10

    # ── Stochastic RSI ───────────────────────────────────────
    if sk_p < sd and sk >= sd and sk < 25:
        reasons_long.append(f"StochRSI Bull Cross ({sk:.0f})"); score_long += 15
    if sk_p > sd and sk <= sd and sk > 75:
        reasons_short.append(f"StochRSI Bear Cross ({sk:.0f})"); score_short += 15

    # ── Bollinger Bands ───────────────────────────────────────
    if price <= bbl_v:
        reasons_long.append("Price at Lower BB"); score_long += 10
    if price >= bbu_v:
        reasons_short.append("Price at Upper BB"); score_short += 10

    # ── Trend-Filter (4h) ─────────────────────────────────────
    if trend_dir == 1:
        score_long  += 10
    elif trend_dir == -1:
        score_short += 10

    # ── Normalisierung auf 0-100 ──────────────────────────────
    score_long  = min(int(score_long),  100)
    score_short = min(int(score_short), 100)

    # Health-Score (wie stabil ist der Trend)
    health = min(int((abs(ef - es) / price) * 1000 * 10 + 50), 100)

    # Win-Probability (Mentor-Score)
    mentor = min(int(score_long if score_long > score_short else score_short), 95)

    if score_long >= MIN_SCORE and score_long > score_short:
        sl_price = price - a * 2
        tp1 = price + a * 1.5
        tp2 = price + a * 3.0
        tp3 = price + a * 5.0
        return {
            "symbol":    symbol,
            "direction": "LONG",
            "price":     price,
            "sl":        sl_price,
            "tp1":       tp1,
            "tp2":       tp2,
            "tp3":       tp3,
            "rsi":       r,
            "score":     score_long,
            "health":    health,
            "mentor":    mentor,
            "atr":       a,
            "reasons":   reasons_long,
        }

    if score_short >= MIN_SCORE and score_short > score_long:
        sl_price = price + a * 2
        tp1 = price - a * 1.5
        tp2 = price - a * 3.0
        tp3 = price - a * 5.0
        return {
            "symbol":    symbol,
            "direction": "SHORT",
            "price":     price,
            "sl":        sl_price,
            "tp1":       tp1,
            "tp2":       tp2,
            "tp3":       tp3,
            "rsi":       r,
            "score":     score_short,
            "health":    health,
            "mentor":    mentor,
            "atr":       a,
            "reasons":   reasons_short,
        }

    return None


# ============================================================
#  SENDEN – Nexus App Webhook (gleich wie TradingView)
# ============================================================

def send_to_nexus_app(signal: dict):
    """
    Schickt das Signal an deine PythonAnywhere-App.
    Format ist exakt wie dein Pine Script es sendet.
    """
    coin = signal["symbol"].replace("/USDT", "")

    def fmt(val): return f"{val:.6f}".rstrip('0').rstrip('.')

    payload = {
        "ticker":  f"BINANCE:{coin}USDT",
        "action":  "",
        "info":    signal["direction"],
        "preis":   fmt(signal["price"]),
        "sl":      fmt(signal["sl"]),
        "tp1":     fmt(signal["tp1"]),
        "tp2":     fmt(signal["tp2"]),
        "tp3":     fmt(signal["tp3"]),
        "score":   str(signal["score"]),
        "health":  str(signal["health"]),
        "hebel":   HEBEL,
        "mentor":  str(signal["mentor"]),
        "rsi":     str(int(signal["rsi"])),
        "rem_time": "",
    }

    try:
        resp = requests.post(NEXUS_APP_URL, json=payload, timeout=10)
        if resp.status_code == 200:
            print(f"    ✅ Nexus App: Signal gesendet ({coin} {signal['direction']})")
        else:
            print(f"    ⚠️  Nexus App Fehler {resp.status_code}: {resp.text[:100]}")
    except Exception as e:
        print(f"    ❌ Nexus App Exception: {e}")


# ============================================================
#  SENDEN – Discord (Backup / direkt)
# ============================================================

def send_to_discord(signal: dict):
    direction = signal["direction"]
    coin      = signal["symbol"].replace("/USDT", "")
    emoji     = "🟢" if direction == "LONG" else "🔴"
    color     = 0x00FF88 if direction == "LONG" else 0xFF3366
    dir_icon  = "▲" if direction == "LONG" else "▼"

    reasons_text = "\n".join(f"• {r}" for r in signal["reasons"])

    def fmt(val): return f"{val:.4f}"

    tier  = "S" if signal["score"] >= 80 else "A" if signal["score"] >= 65 else "B" if signal["score"] >= 50 else "C"
    tier_icons = {"S": "⭐", "A": "✅", "B": "⚠️", "C": "❌"}

    embed = {
        "title":       f"{emoji} {dir_icon} {direction} Signal  –  {coin}/USDT",
        "color":       color,
        "description": f"**{tier_icons[tier]} {tier}-TIER** | Score {signal['score']}/100\n\n{reasons_text}",
        "fields": [
            {"name": "💰 Entry",       "value": f"`${fmt(signal['price'])}`",  "inline": True},
            {"name": "🛑 Stop Loss",   "value": f"`${fmt(signal['sl'])}`",     "inline": True},
            {"name": "📊 RSI",         "value": f"`{signal['rsi']:.1f}`",      "inline": True},
            {"name": "🎯 TP1 (Scalp)", "value": f"`${fmt(signal['tp1'])}`",    "inline": True},
            {"name": "🎯 TP2 (Swing)", "value": f"`${fmt(signal['tp2'])}`",    "inline": True},
            {"name": "🎯 TP3 (Run)",   "value": f"`${fmt(signal['tp3'])}`",    "inline": True},
            {"name": "💚 Health",      "value": f"`{signal['health']}%`",      "inline": True},
            {"name": "🤖 Win Prob",    "value": f"`{signal['mentor']}%`",      "inline": True},
            {"name": "📏 ATR",         "value": f"`{signal['atr']:.4f}`",      "inline": True},
        ],
        "footer": {
            "text": f"NEXUS Scanner (lokaler Bot)  •  {datetime.now().strftime('%d.%m.%Y %H:%M')} | ACD Matrix v2.4 | @Oezkan1983"
        },
    }

    payload = {"embeds": [embed]}
    try:
        resp = requests.post(DISCORD_WEBHOOK_URL, json=payload, timeout=10)
        if resp.status_code in (200, 204):
            print(f"    ✅ Discord: gesendet ({coin} {direction})")
        else:
            print(f"    ⚠️  Discord Fehler {resp.status_code}")
    except Exception as e:
        print(f"    ❌ Discord Exception: {e}")


# ============================================================
#  SENDEN – Telegram
# ============================================================

def send_to_telegram(signal: dict):
    direction = signal["direction"]
    coin      = signal["symbol"].replace("/USDT", "")
    emoji     = "🟢" if direction == "LONG" else "🔴"
    reasons   = "\n".join(f"• {r}" for r in signal["reasons"])

    def fmt(val): return f"{val:.4f}"

    text = (
        f"{emoji} <b>NEXUS SIGNAL: {coin} {direction}</b>\n"
        f"━━━━━━━━━━━━━━━━\n"
        f"💰 Entry: <code>${fmt(signal['price'])}</code>\n"
        f"🛡 SL: <code>${fmt(signal['sl'])}</code>\n"
        f"🎯 TP1: <code>${fmt(signal['tp1'])}</code>\n"
        f"🎯 TP2: <code>${fmt(signal['tp2'])}</code>\n"
        f"🎯 TP3: <code>${fmt(signal['tp3'])}</code>\n"
        f"━━━━━━━━━━━━━━━━\n"
        f"📊 Score: {signal['score']}/100 | Health: {signal['health']}%\n"
        f"📈 RSI: {signal['rsi']:.1f} | Win: {signal['mentor']}% | Lev: {HEBEL}x\n"
        f"━━━━━━━━━━━━━━━━\n"
        f"{reasons}\n"
        f"🤖 <i>ACD Matrix v2.4 | @Oezkan1983</i>"
    )

    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    try:
        resp = requests.post(url, json={
            "chat_id": TELEGRAM_CHAT_ID,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True
        }, timeout=5)
        if resp.json().get("ok"):
            print(f"    ✅ Telegram: gesendet ({coin} {direction})")
        else:
            print(f"    ⚠️  Telegram Fehler: {resp.json().get('description')}")
    except Exception as e:
        print(f"    ❌ Telegram Exception: {e}")


# ============================================================
#  DATEN HOLEN
# ============================================================

def fetch_ohlcv(exchange, symbol: str, timeframe: str, limit: int = 200) -> pd.DataFrame | None:
    try:
        raw = exchange.fetch_ohlcv(symbol, timeframe, limit=limit)
        if not raw or len(raw) < 60:
            return None
        df = pd.DataFrame(raw, columns=["timestamp", "open", "high", "low", "close", "volume"])
        df["timestamp"] = pd.to_datetime(df["timestamp"], unit="ms")
        df.set_index("timestamp", inplace=True)
        return df
    except Exception as e:
        print(f"  ⚠️  Datenfehler {symbol}: {e}")
        return None


# ============================================================
#  HAUPT-SCAN
# ============================================================

def run_scan(exchange):
    now = datetime.now().strftime("%d.%m.%Y %H:%M:%S")
    print(f"\n{'═'*55}")
    print(f"  🚀 NEXUS Scanner startet  |  {now}")
    print(f"  Timeframe: {TIMEFRAME} + {TF_TREND} Trend  |  Coins: {len(COINS)}")
    print(f"  Min-Score: {MIN_SCORE}/100")
    print(f"{'═'*55}")

    signals = []
    skipped = []

    for symbol in COINS:
        # Hauptdaten holen
        df = fetch_ohlcv(exchange, symbol, TIMEFRAME)
        if df is None:
            skipped.append(symbol)
            continue

        # Trend-Zeitrahmen holen (optional, None ist ok)
        df_trend = fetch_ohlcv(exchange, symbol, TF_TREND, limit=60)

        signal = analyze(df, df_trend, symbol)

        rsi_now = calc_rsi(df["close"]).iloc[-1]
        coin    = symbol.replace("/USDT", "")

        if signal:
            score = signal["score"]
            print(f"  {'🟢' if signal['direction']=='LONG' else '🔴'} SIGNAL: {coin:10s} {signal['direction']:5s}  Score={score}  RSI={rsi_now:.0f}")
            signals.append(signal)

            # An alle Kanäle schicken
            send_to_nexus_app(signal)
            time.sleep(0.3)
            send_to_discord(signal)
            time.sleep(0.3)
            send_to_telegram(signal)
            time.sleep(0.5)
        else:
            print(f"  ⬜ Kein Signal:  {coin:10s}  RSI={rsi_now:.0f}")

        time.sleep(0.35)  # Binance Rate-Limit

    # Zusammenfassung
    print(f"\n{'─'*55}")
    print(f"  Fertig: {len(signals)} Signal(e) gefunden")
    if skipped:
        print(f"  Übersprungen: {', '.join(s.replace('/USDT','') for s in skipped)}")
    print(f"  Nächster Scan in {SCAN_INTERVAL}s ({SCAN_INTERVAL//60} Min)...")
    print(f"{'═'*55}\n")

    return signals


# ============================================================
#  START
# ============================================================

def main():
    print("═" * 55)
    print("  NEXUS PRO – Lokaler Signal-Scanner")
    print("  Sendet an: Nexus App + Discord + Telegram")
    print("═" * 55)
    print(f"\n  Exchange:  {EXCHANGE_NAME.upper()}")
    print(f"  Timeframe: {TIMEFRAME}  (Trend: {TF_TREND})")
    print(f"  Coins:     {len(COINS)}")
    print(f"  Intervall: alle {SCAN_INTERVAL}s")
    print(f"\n  Drücke STRG+C zum Beenden\n")

    try:
        exchange = getattr(ccxt, EXCHANGE_NAME)({"enableRateLimit": True})
        exchange.load_markets()
        print(f"  ✅ Exchange verbunden: {exchange.name}\n")
    except Exception as e:
        print(f"  ❌ Exchange-Verbindung fehlgeschlagen: {e}")
        return

    scan_count = 0

    while True:
        try:
            scan_count += 1
            print(f"  Scan #{scan_count}")
            run_scan(exchange)
            time.sleep(SCAN_INTERVAL)

        except KeyboardInterrupt:
            print("\n\n  Scanner gestoppt. Tschüss! 👋")
            break
        except ccxt.NetworkError as e:
            print(f"\n  ⚠️  Netzwerkfehler: {e}")
            print("  Warte 30s und versuche es erneut...")
            time.sleep(30)
        except Exception as e:
            print(f"\n  ❌ Fehler: {e}")
            print("  Warte 60s...")
            time.sleep(60)


if __name__ == "__main__":
    main()
