import json
import os
import time
from datetime import datetime, timezone
import requests
import firebase_admin
from firebase_admin import credentials, firestore, messaging

STABLE_COINS = {
    "USDT", "USDC", "USD1", "FDUSD", "TUSD", "USDE", "USDP", "DAI",
    "BUSD", "BFUSD", "RLUSD", "PYUSD", "XUSD", "GUSD", "FRAXUSD", "USDD",
    "USTC", "EUR", "AEUR", "EURI", "EURC", "EURT", "GBP", "TRY", "TRYB",
    "PAXG", "XAUT", "WBTC", "STETH", "WETH"
}

HTTP_HEADERS = {"User-Agent": "FaradayCloudHunter/1.0"}


def is_stable_or_pegged(sym: str, price_usd: float = 0.0, chg_24h: float = 99.0) -> bool:
    clean = (sym or "").strip().upper()
    if not clean or clean in STABLE_COINS:
        return True
    if (clean.endswith("USD") or clean.endswith("EUR") or clean.startswith("USD")) and (
        price_usd == 0.0 or 0.96 <= price_usd <= 1.04
    ):
        return True
    if 0.985 <= price_usd <= 1.015 and abs(chg_24h) < 0.65:
        return True
    return False


def init_firebase():
    sa_raw = os.environ.get("FIREBASE_SA_JSON", "").strip()
    if not sa_raw:
        raise RuntimeError("FIREBASE_SA_JSON secret tanimli degil!")
    sa_dict = json.loads(sa_raw)
    if not firebase_admin._apps:
        cred = credentials.Certificate(sa_dict)
        firebase_admin.initialize_app(cred)
    return firestore.client()


def send_telegram(text: str):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": text, "disable_web_page_preview": True},
            timeout=10,
        )
    except Exception as e:
        print(f"[TG_WARN] {e}")


def push_fcm_signal(sig: dict):
    """Sends data-only FCM push to 'all_signals' topic (received directly by Faraday Android APK!)."""
    try:
        data_payload = {
            "id": str(sig["id"]),
            "coinSymbol": str(sig["coinSymbol"]),
            "titleTr": str(sig["titleTr"]),
            "summaryTr": str(sig["summaryTr"]),
            "sourceName": str(sig["sourceName"]),
            "sourceCount": str(sig.get("sourceCount", 1)),
            "eventType": str(sig["eventType"]),
            "impactScore": str(sig["impactScore"]),
            "probabilityPercent": str(sig.get("probabilityPercent", 80)),
            "riskNoteTr": str(sig.get("riskNoteTr", "")),
            "isRedBulletin": "true" if sig.get("isRedBulletin") else "false",
            "priceAtSignalUsd": str(sig.get("priceAtSignalUsd", 0.0)),
        }
        msg = messaging.Message(data=data_payload, topic="all_signals")
        resp = messaging.send(msg)
        print(f"[FCM_OK] {sig['coinSymbol']} -> {resp}")
    except Exception as e:
        print(f"[FCM_WARN] {e}")


def check_btc_circuit_breaker():
    """BTC 5m / 15m Red-Light Circuit Breaker: locks new longs when BTC dumps sharply."""
    try:
        r = requests.get(
            "https://api.bybit.com/v5/market/kline?category=linear&symbol=BTCUSDT&interval=5&limit=4",
            headers=HTTP_HEADERS,
            timeout=10,
        )
        arr = r.json().get("result", {}).get("list", [])
        if len(arr) < 4:
            return False, 0.0, 0.0
        # Bybit is newest-first
        open_15m = float(arr[3][1])
        open_5m = float(arr[0][1])
        close_now = float(arr[0][4])
        pct_15m = ((close_now - open_15m) / open_15m) * 100.0 if open_15m > 0 else 0.0
        pct_5m = ((close_now - open_5m) / open_5m) * 100.0 if open_5m > 0 else 0.0
        locked = (pct_15m <= -0.80) or (pct_5m <= -0.55)
        return locked, pct_15m, pct_5m
    except Exception as e:
        print(f"[BTC_BREAKER_WARN] {e}")
        return False, 0.0, 0.0


def fetch_bybit_linear_tickers():
    r = requests.get(
        "https://api.bybit.com/v5/market/tickers?category=linear",
        headers=HTTP_HEADERS,
        timeout=15,
    )
    items = r.json().get("result", {}).get("list", [])
    out = {}
    for o in items:
        sym = o.get("symbol", "")
        if not sym.endswith("USDT"):
            continue
        base = sym[:-4].upper()
        last = float(o.get("lastPrice") or 0)
        chg24 = float(o.get("price24hPcnt") or 0) * 100.0
        turn = float(o.get("turnover24h") or 0)
        oi = float(o.get("openInterestValue") or 0)
        fund = float(o.get("fundingRate") or 0)
        if last <= 0 or is_stable_or_pegged(base, last, chg24):
            continue
        out[base] = {
            "symbol": base,
            "price": last,
            "chg24": chg24,
            "turn24": turn,
            "oi": oi,
            "vol_to_oi": (turn / oi) if oi > 200_000 else 0.0,
            "funding": fund,
        }
    return out


def fetch_binance_spot_symbols():
    try:
        r = requests.get("https://api.binance.com/api/v3/ticker/24hr", headers=HTTP_HEADERS, timeout=15)
        if r.status_code != 200:
            return set()
        return {
            o["symbol"][:-4].upper()
            for o in r.json()
            if o.get("symbol", "").endswith("USDT") and float(o.get("quoteVolume") or 0) >= 500_000
        }
    except Exception:
        return set()


def fetch_bybit_klines(symbol: str, interval: str = "60", limit: int = 16):
    r = requests.get(
        f"https://api.bybit.com/v5/market/kline?category=linear&symbol={symbol}USDT&interval={interval}&limit={limit}",
        headers=HTTP_HEADERS,
        timeout=10,
    )
    arr = r.json().get("result", {}).get("list", [])
    # Reverse to chronological order (oldest -> newest)
    arr.reverse()
    return arr


def analyze_rocket_ignition(ticker: dict, binance_syms: set):
    """
    Calibrated 4-Phase Composite Rocket Ignition (MAGMA / CLO / FIGHT / RIVER / ICNT / BANK DNA):
    - Vol/OI >= 3.0x, Turn >= $8M, 24h in +2.2%..+24%, Funding <= +0.025% (never chases blown tops!)
    - 1h SMA12 Trend Filter (price above 12h mean -> blocks dead-cat bounces!)
    - Full green 1h OR 15m ignition body (upper wick <= 32%) with 2.4x+ volume surge!
    """
    sym = ticker["symbol"]
    if not (2.2 <= ticker["chg24"] <= 24.0):
        return None
    if ticker["turn24"] < 8_000_000 or ticker["vol_to_oi"] < 3.0:
        return None
    if ticker["funding"] > 0.00025:
        return None

    kl_1h = fetch_bybit_klines(sym, "60", 14)
    if len(kl_1h) < 12:
        return None
    closes_1h = [float(c[4]) for c in kl_1h[-12:]]
    sma12 = sum(closes_1h) / len(closes_1h)
    cur_close = closes_1h[-1]
    if sma12 <= 0 or cur_close < sma12 * 1.005:
        return None

    # Check latest 1h candle or previous 1h candle
    cand = kl_1h[-1] if float(kl_1h[-1][6]) >= float(kl_1h[-2][6]) * 0.6 else kl_1h[-2]
    o, h, l, c, vol = float(cand[1]), float(cand[2]), float(cand[3]), float(cand[4]), float(cand[6])
    if o <= 0 or c <= o:
        return None
    chg_1h = ((c - o) / o) * 100.0
    rng = max(h - l, c * 0.0001)
    up_wick_pct = int(((h - max(o, c)) / rng) * 100)
    base_vols = [float(x[6]) for x in kl_1h[-8:-2]]
    avg_base = sum(base_vols) / max(len(base_vols), 1)
    surge = vol / max(avg_base, 1.0)

    if not (2.5 <= chg_1h <= 13.5 and surge >= 2.4 and up_wick_pct <= 32):
        return None

    entry = ticker["price"]
    stop = entry * 0.970   # -3.0% strict risk cap
    tp1 = entry * 1.050    # +5.0% TP1 (sell half, move stop to breakeven!)
    tp2 = entry * 1.105    # +10.5% TP2
    is_bybit_only = sym not in binance_syms
    ex_label = "⚡ Bybit Özel" if is_bybit_only else "🔥 Binance + Bybit"
    fund_note = "fonlama eksi (short sıkışması)" if ticker["funding"] <= -0.0001 else "fonlama sakin"

    return {
        "symbol": sym,
        "exchange": "BYBIT" if is_bybit_only else "BINANCE+BYBIT",
        "ex_label": ex_label,
        "entry": entry,
        "stop": stop,
        "tp1": tp1,
        "tp2": tp2,
        "chg_1h": chg_1h,
        "surge": surge,
        "vol_to_oi": ticker["vol_to_oi"],
        "up_wick_pct": up_wick_pct,
        "funding": ticker["funding"],
        "fund_note": fund_note,
    }


def check_exit_signals_for_shadow_and_open(db, bybit_tickers: dict):
    """Monitors active Shadow Paper-Wallet trades AND notifies on TP1 / TP2 / STOP / Top Wick / Funding Blow-Off!"""
    now_ms = int(time.time() * 1000)
    docs = list(db.collection("shadow_signals").where("outcome", "==", "PENDING").stream())
    wallet_ref = db.collection("app_config").document("paper_wallet")
    wallet_doc = wallet_ref.get()
    wallet = wallet_doc.to_dict() if wallet_doc.exists else {
        "balanceUsd": 1000.0,
        "wins": 0,
        "losses": 0,
        "totalTrades": 0,
    }

    for doc in docs:
        d = doc.to_dict()
        sym = d.get("coinSymbol", "")
        tk = bybit_tickers.get(sym)
        if not tk:
            continue
        price = tk["price"]
        entry = float(d.get("entryPriceUsd") or 0)
        stop = float(d.get("stopPriceUsd") or 0)
        tp1 = float(d.get("tp1PriceUsd") or 0)
        tp2 = float(d.get("tp2PriceUsd") or 0)
        tp1_notified = bool(d.get("tp1Notified", False))
        created_ms = int(d.get("createdAtMs") or now_ms)
        if entry <= 0:
            continue

        pnl_pct = ((price - entry) / entry) * 100.0
        max_hi = max(float(d.get("maxHighUsd") or entry), price)
        min_lo = min(float(d.get("minLowUsd") or entry), price)
        peak_pnl = ((max_hi - entry) / entry) * 100.0
        pullback = ((max_hi - price) / max_hi) * 100.0 if max_hi > 0 else 0.0

        # Check latest 1h upper wick if in profit >= +2.5%
        top_wick = 0
        if pnl_pct >= 2.5:
            try:
                kl = fetch_bybit_klines(sym, "60", 2)
                if kl:
                    c = kl[-1]
                    o, h, l, cl = float(c[1]), float(c[2]), float(c[3]), float(c[4])
                    rng = max(h - l, cl * 0.0001)
                    if rng > cl * 0.012:
                        top_wick = int(((h - max(o, cl)) / rng) * 100)
            except Exception:
                pass

        # TP1 Reached -> Notify + lock breakeven stop!
        if not tp1_notified and tp1 > 0 and price >= tp1:
            doc.reference.update({"tp1Notified": True, "stopPriceUsd": entry * 1.003, "maxHighUsd": max_hi})
            sig_id = f"CLOUD_TP1_{sym}_{now_ms // (4 * 3600_000)}"
            exit_sig = {
                "id": sig_id,
                "coinSymbol": sym,
                "titleTr": f"{sym} • 🎯 1. Kâr Durağı Geldi (+%{pnl_pct:.1f})",
                "summaryTr": f"Bulut Nöbeti: {sym} +%{pnl_pct:.1f} ile 1. durağa ulaştı! Yarısını satıp stopu girişe çekersen risk sıfırlanır.",
                "sourceName": "Faraday 7/24 Bulut Nöbeti",
                "sourceCount": 2,
                "eventType": "PROFIT_GUARD",
                "impactScore": 95,
                "probabilityPercent": 92,
                "riskNoteTr": "Stop başabaşa çekildi.",
                "isRedBulletin": False,
                "priceAtSignalUsd": price,
                "createdAtMs": now_ms,
            }
            db.collection("signals").document(sig_id).set(exit_sig)
            push_fcm_signal(exit_sig)
            send_telegram(f"🎯 SATIŞ / KÂR KİLİDİ: {sym} (+%{pnl_pct:.1f})\nFiyat: ${price:.5g}\nYarısını sat, kalanı girişe stop çek!")
            continue

        outcome = "PENDING"
        exit_reason = ""
        if tp2 > 0 and price >= tp2:
            outcome = "TP2_HIT"
            exit_reason = f"🚀 2. Hedef Geldi (+%{pnl_pct:.1f})"
        elif tk["funding"] >= 0.0008 and pnl_pct >= 3.0:
            outcome = "TP1_HIT"
            exit_reason = f"🚨 Fonlama Patladı (+%{tk['funding']*100:.2f}) — Tepede Kâr Al (+%{pnl_pct:.1f})"
        elif top_wick >= 45 and pnl_pct >= 2.5:
            outcome = "TP1_HIT"
            exit_reason = f"🚨 Tepe Üst Fitili (%{top_wick}) — Büyükler Boşaltıyor (+%{pnl_pct:.1f})"
        elif peak_pnl >= 6.0 and pullback >= 2.8:
            outcome = "TP1_HIT"
            exit_reason = f"💰 İz Süren Kâr Kalkanı (Zirve +%{peak_pnl:.1f} -> +%{pnl_pct:.1f})"
        elif stop > 0 and price <= stop:
            outcome = "TP1_HIT" if tp1_notified else "STOP_HIT"
            exit_reason = f"🛡️ Stop Tetiklendi ({pnl_pct:+.1f}%)"
        elif (now_ms - created_ms) >= 18 * 3600_000:
            outcome = "EXPIRED"
            exit_reason = f"⏱️ 18s Süre Doldu ({pnl_pct:+.1f}%)"

        if outcome != "PENDING":
            # Net P&L on $100 virtual position minus 0.2% round-trip commission
            net_pct = pnl_pct - 0.2
            pnl_usd = 100.0 * (net_pct / 100.0)
            wallet["balanceUsd"] = round(float(wallet.get("balanceUsd", 1000.0)) + pnl_usd, 2)
            wallet["totalTrades"] = int(wallet.get("totalTrades", 0)) + 1
            if net_pct >= 0:
                wallet["wins"] = int(wallet.get("wins", 0)) + 1
            else:
                wallet["losses"] = int(wallet.get("losses", 0)) + 1
            wallet["updatedAtMs"] = now_ms
            wallet_ref.set(wallet, merge=True)

            doc.reference.update({
                "outcome": outcome,
                "exitPriceUsd": price,
                "netPnlPct": round(net_pct, 2),
                "maxHighUsd": max_hi,
                "minLowUsd": min_lo,
                "resolvedAtMs": now_ms,
                "exitReasonTr": exit_reason,
            })

            if outcome in {"TP2_HIT", "TP1_HIT", "STOP_HIT"}:
                sig_id = f"CLOUD_EXIT_{sym}_{now_ms // (4 * 3600_000)}"
                exit_sig = {
                    "id": sig_id,
                    "coinSymbol": sym,
                    "titleTr": f"{sym} • {exit_reason}",
                    "summaryTr": f"7/24 Bulut Çıkış Sinyali: {exit_reason}. Sanal Kasa: ${wallet['balanceUsd']} ({wallet['wins']}K / {wallet['losses']}Z).",
                    "sourceName": "Faraday 7/24 Bulut Çıkış",
                    "sourceCount": 2,
                    "eventType": "PROFIT_GUARD" if net_pct >= 0 else "SELL_PRESSURE",
                    "impactScore": 95,
                    "probabilityPercent": 90,
                    "riskNoteTr": exit_reason,
                    "isRedBulletin": False,
                    "priceAtSignalUsd": price,
                    "createdAtMs": now_ms,
                }
                db.collection("signals").document(sig_id).set(exit_sig)
                push_fcm_signal(exit_sig)
                send_telegram(f"{exit_reason}\nCoin: {sym} | Fiyat: ${price:.5g}\nSanal Kasa: ${wallet['balanceUsd']} ({wallet['wins']}K/{wallet['losses']}Z)")
        else:
            doc.reference.update({"maxHighUsd": max_hi, "minLowUsd": min_lo})


def main():
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    print(f"=== Faraday 7/24 Cloud Hunter Started: {now_str} ===")
    db = init_firebase()

    btc_locked, btc_15m, btc_5m = check_btc_circuit_breaker()
    print(f"[BTC] 15m={btc_15m:+.2f}% 5m={btc_5m:+.2f}% locked={btc_locked}")

    bybit_tickers = fetch_bybit_linear_tickers()
    binance_syms = fetch_binance_spot_symbols()
    print(f"[MARKETS] Bybit={len(bybit_tickers)} Binance={len(binance_syms)}")

    # 1. Always run Exit / Profit Guard & Paper Wallet tracking (even when BTC is red!)
    check_exit_signals_for_shadow_and_open(db, bybit_tickers)

    if btc_locked:
        print("[LOCKED] BTC Kirmizi Salter aktif — yeni alim sinyali uretilmiyor.")
        return

    # 2. Scan for Calibrated Rocket Ignitions
    candidates = sorted(
        [t for t in bybit_tickers.values() if t["vol_to_oi"] >= 3.0 and t["turn24"] >= 8_000_000 and 2.2 <= t["chg24"] <= 24.0],
        key=lambda x: x["vol_to_oi"],
        reverse=True,
    )[:18]

    now_ms = int(time.time() * 1000)
    bucket_4h = now_ms // (4 * 3600_000)
    emitted = 0

    for tk in candidates:
        rk = analyze_rocket_ignition(tk, binance_syms)
        if not rk:
            continue
        sig_id = f"CLOUD_ROCKET_{rk['symbol']}_{bucket_4h}"
        sig_ref = db.collection("signals").document(sig_id)
        if sig_ref.get().exists:
            continue  # 4h cooldown per coin -> zero spam!

        plan_line = (
            f"🛡️ Stop: ${rk['stop']:.5g} (-3.0%) • "
            f"🎯 1. Durak: ${rk['tp1']:.5g} (+5.0%) • "
            f"🚀 2. Durak: ${rk['tp2']:.5g} (+10.5%)"
        )
        sig_doc = {
            "id": sig_id,
            "coinSymbol": rk["symbol"],
            "titleTr": f"🚀 {rk['symbol']} • 7/24 Bulut Roket Ateşleme ({rk['ex_label']})",
            "summaryTr": (
                f"{rk['ex_label']} tarafında son 1 saatte +{rk['chg_1h']:.1f}% dolu yeşil gövde "
                f"(üst fitil %{rk['up_wick_pct']}), {rk['surge']:.1f}x hacim ve {rk['vol_to_oi']:.1f}x Hacim/OI enerjisi "
                f"({rk['fund_note']}). {plan_line}"
            ),
            "sourceName": f"Faraday 7/24 Bulut ({rk['exchange']})",
            "sourceCount": 2,
            "eventType": "ROCKET_IGNITION",
            "impactScore": 94,
            "probabilityPercent": 85,
            "riskNoteTr": "7/24 Bulut 4 Fazlı Onay • 1h SMA12 Üstü • Tepe Fitili Temiz",
            "isRedBulletin": False,
            "priceAtSignalUsd": rk["entry"],
            "createdAtMs": now_ms,
        }
        sig_ref.set(sig_doc)

        # Register into Shadow Paper-Trading Wallet automatically
        db.collection("shadow_signals").document(sig_id).set({
            "signalId": sig_id,
            "coinSymbol": rk["symbol"],
            "hunterType": "CLOUD_ROCKET_IGNITION",
            "exchange": rk["exchange"],
            "entryPriceUsd": rk["entry"],
            "stopPriceUsd": rk["stop"],
            "tp1PriceUsd": rk["tp1"],
            "tp2PriceUsd": rk["tp2"],
            "maxHighUsd": rk["entry"],
            "minLowUsd": rk["entry"],
            "outcome": "PENDING",
            "tp1Notified": False,
            "createdAtMs": now_ms,
        })

        push_fcm_signal(sig_doc)
        send_telegram(
            f"🚀 ALIM / ROKET SİNYALİ: {rk['symbol']} ({rk['ex_label']})\n"
            f"Giriş: ${rk['entry']:.5g} | 1s: +{rk['chg_1h']:.1f}% | Hacim: {rk['surge']:.1f}x | Vol/OI: {rk['vol_to_oi']:.1f}x\n"
            f"{plan_line}"
        )
        emitted += 1
        print(f"[EMITTED] {rk['symbol']} @ ${rk['entry']}")
        if emitted >= 3:
            break

    print(f"=== Scan Complete | New Signals: {emitted} ===")


if __name__ == "__main__":
    main()
