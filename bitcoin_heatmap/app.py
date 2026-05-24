from flask import Flask, render_template, jsonify
import websocket
import json
import threading
import time
import random
import math
from collections import deque
from datetime import datetime

app = Flask(__name__)

liquidations = deque(maxlen=200000)
current_price = 0
ws_connected = False
lock = threading.Lock()

# ── Demo mode: generates realistic synthetic liquidation data ──
DEMO_MODE = False  # switched to True automatically if live WS fails 3x

_ws_fail_count = 0


def on_message(ws, message):
    global current_price
    try:
        data = json.loads(message)

        # Bybit liquidation format
        if data.get("topic", "").startswith("liquidation."):
            d = data.get("data", {})
            price = float(d.get("price", 0))
            size  = float(d.get("size", 0))
            side  = d.get("side", "Sell")   # Buy=short liq, Sell=long liq
            ts    = int(d.get("updatedTime", time.time() * 1000))

            # Normalize to Binance convention: SELL=long liq, BUY=short liq
            normalized_side = "SELL" if side == "Sell" else "BUY"

            if price > 0 and size > 0:
                with lock:
                    current_price = price
                    liquidations.append({
                        "time": ts // 1000,
                        "price": price,
                        "qty": size,
                        "side": normalized_side,
                        "value": price * size,
                    })
    except Exception as e:
        print(f"Parse error: {e}")


def on_error(ws, error):
    global ws_connected, _ws_fail_count, DEMO_MODE
    ws_connected = False
    _ws_fail_count += 1
    print(f"WS error: {error}")
    if _ws_fail_count >= 3 and not DEMO_MODE:
        DEMO_MODE = True
        print("Live WebSocket blocked — switching to DEMO MODE with synthetic data")
        threading.Thread(target=demo_generator, daemon=True).start()


def on_close(ws, close_status_code, close_msg):
    global ws_connected
    ws_connected = False
    print("WS closed")


def on_open(ws):
    global ws_connected
    ws_connected = True
    print("Connected to Bybit liquidation stream")
    ws.send(json.dumps({"op": "subscribe", "args": ["liquidation.BTCUSDT"]}))


def ws_runner():
    while True:
        if DEMO_MODE:
            time.sleep(5)
            continue
        try:
            ws = websocket.WebSocketApp(
                "wss://stream.bybit.com/v5/public/linear",
                on_message=on_message,
                on_error=on_error,
                on_close=on_close,
                on_open=on_open,
            )
            ws.run_forever(ping_interval=20, ping_timeout=10)
        except Exception as e:
            print(f"WS runner error: {e}")
        if not DEMO_MODE:
            print("Reconnecting in 5s...")
            time.sleep(5)


def demo_generator():
    """Generate realistic synthetic BTC liquidation data for demo/offline mode."""
    global current_price, ws_connected
    ws_connected = True  # show as "connected" in demo mode

    price = 107_000.0
    vol = 0.0008  # per-tick volatility
    trend = 0.0

    # Pre-fill 2 hours of historical data
    now = int(time.time())
    for i in range(7200, 0, -1):
        t = now - i
        price += price * random.gauss(trend, vol)
        price = max(90_000, min(130_000, price))
        trend = trend * 0.95 + random.gauss(0, 0.0001)

        # Liquidation events: Poisson-distributed, more during volatile moves
        intensity = abs(random.gauss(0, vol)) * 50 + 0.3
        n_events = max(0, int(random.expovariate(1 / intensity)))
        for _ in range(n_events):
            # Liquidated price clusters around current price ± spread
            liq_price = price + random.gauss(0, price * 0.003)
            size = random.lognormvariate(0.5, 1.2)  # BTC
            # When price drops → long liquidations more likely (SELL orders)
            side = "SELL" if (trend < 0 and random.random() < 0.7) or random.random() < 0.45 else "BUY"
            with lock:
                liquidations.append({
                    "time": t + random.randint(0, 59),
                    "price": round(liq_price, 1),
                    "qty": round(size, 3),
                    "side": side,
                    "value": liq_price * size,
                })

    with lock:
        current_price = price
    print(f"Demo: pre-filled {len(liquidations)} liquidations, price=${price:,.0f}")

    # Live stream of new events
    while True:
        price += price * random.gauss(trend, vol)
        price = max(90_000, min(130_000, price))
        trend = trend * 0.95 + random.gauss(0, 0.0001)

        # Occasional volatility spike
        if random.random() < 0.005:
            trend += random.choice([-1, 1]) * 0.003
            vol = 0.003

        vol = vol * 0.99 + 0.0008 * 0.01

        intensity = abs(trend) * 200 + abs(random.gauss(0, vol)) * 80 + 0.5
        n_events = max(0, int(random.expovariate(1 / intensity)))
        for _ in range(n_events):
            liq_price = price + random.gauss(0, price * 0.002)
            size = random.lognormvariate(0.4, 1.1)
            side = "SELL" if (trend < 0 and random.random() < 0.72) or random.random() < 0.45 else "BUY"
            with lock:
                current_price = price
                liquidations.append({
                    "time": int(time.time()),
                    "price": round(liq_price, 1),
                    "qty": round(size, 3),
                    "side": side,
                    "value": liq_price * size,
                })

        time.sleep(random.uniform(0.3, 1.2))


threading.Thread(target=ws_runner, daemon=True).start()


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/heatmap")
def get_heatmap():
    now = int(time.time())
    window = 7200  # 2 hours
    start_time = now - window

    with lock:
        liq_list = list(liquidations)
        price = current_price

    recent = [l for l in liq_list if l["time"] >= start_time]

    num_time_buckets = 120  # 1 min each
    time_bucket_size = 60

    if price > 0:
        center = price
    elif recent:
        center = recent[-1]["price"]
    else:
        return jsonify({"error": "Warte auf erste Daten vom WebSocket..."})

    num_price_buckets = 100
    price_bucket_size = 100  # $100 per bucket
    min_price = center - (num_price_buckets / 2) * price_bucket_size

    # net[price][time] = longs_value - shorts_value (in $K)
    net = [[0.0] * num_time_buckets for _ in range(num_price_buckets)]
    longs_total_per_bucket = [[0.0] * num_time_buckets for _ in range(num_price_buckets)]
    shorts_total_per_bucket = [[0.0] * num_time_buckets for _ in range(num_price_buckets)]

    for liq in recent:
        t_offset = liq["time"] - start_time
        t_bucket = max(0, min(int(t_offset / time_bucket_size), num_time_buckets - 1))
        p_bucket = int((liq["price"] - min_price) / price_bucket_size)

        if 0 <= p_bucket < num_price_buckets:
            val_k = liq["value"] / 1000
            if liq["side"] == "SELL":  # SELL order = long position liquidated
                longs_total_per_bucket[p_bucket][t_bucket] += val_k
                net[p_bucket][t_bucket] += val_k
            else:  # BUY order = short position liquidated
                shorts_total_per_bucket[p_bucket][t_bucket] += val_k
                net[p_bucket][t_bucket] -= val_k

    time_labels = [
        datetime.utcfromtimestamp(start_time + i * time_bucket_size).strftime("%H:%M")
        for i in range(num_time_buckets)
    ]
    price_labels = [
        f"${min_price + i * price_bucket_size:,.0f}"
        for i in range(num_price_buckets)
    ]

    long_val = sum(l["value"] for l in recent if l["side"] == "SELL")
    short_val = sum(l["value"] for l in recent if l["side"] == "BUY")

    return jsonify({
        "net": net,
        "time_labels": time_labels,
        "price_labels": price_labels,
        "current_price": price,
        "min_price": min_price,
        "price_bucket_size": price_bucket_size,
        "stats": {
            "count": len(recent),
            "total_m": (long_val + short_val) / 1_000_000,
            "long_m": long_val / 1_000_000,
            "short_m": short_val / 1_000_000,
        },
        "ws_connected": ws_connected or DEMO_MODE,
        "demo_mode": DEMO_MODE,
    })


@app.route("/api/recent")
def get_recent():
    with lock:
        recent = list(liquidations)[-80:]
    recent.reverse()
    return jsonify([
        {
            **l,
            "time_str": datetime.utcfromtimestamp(l["time"]).strftime("%H:%M:%S"),
            "type": "LONG" if l["side"] == "SELL" else "SHORT",
            "value_k": round(l["value"] / 1000, 1),
        }
        for l in recent
    ])


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=False, threaded=True)
