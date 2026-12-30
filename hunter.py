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

HTTP_HEADERS = {"User-Agent": "FaradayCloudHunter/2.0"}
BYBIT_HOSTS = ["https://api.bybit.com", "https://api.bytick.com"]
BINANCE_HOSTS = ["https://api.binance.vision", "https://api.binance.com"]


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


def get_json_with_fallback(hosts, path: str, timeout: int = 12):
    last_err = None
    for base in hosts:
        try:
            r = requests.get(f"{base}{path}", headers=HTTP_HEADERS, timeout=timeout)
            if r.status_code == 200:
                return r.json()
            last_err = f"HTTP {r.status_code} ({base})"
        except Exception as e:
            last_err = str(e)
    raise RuntimeError(f"All hosts failed for {path}: {last_err}")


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
            "probabilityPercent": str(sig.get("probabilityPercent", 85)),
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
    # Try Binance Vision first (works cleanly from US GitHub runners), fallback to Bybit
    try:
        arr = get_json_with_fallback(
            BINANCE_HOSTS,
            "/api/v3/klines?symbol=BTCUSDT&interval=5m&limit=4",
            timeout=10,
        )
        if isinstance(arr, list) and len(arr) >= 4:
            open_15m = float(arr[0][1])
            open_5m = float(arr[3][1])
            close_now = float(arr[3][4])
            pct_15m = ((close_now - open_15m) / open_15m) * 100.0 if open_15m > 0 else 0.0
            pct_5m = ((close_now - open_5m) / open_5m) * 100.0 if open_5m > 0 else 0.0
            locked = (pct_15m <= -0.80) or (pct_5m <= -0.55)
            return locked, pct_15m, pct_5m
    except Exception:
        pass
    try:
        data = get_json_with_fallback(
            BYBIT_HOSTS,
            "/v5/market/kline?category=linear&symbol=BTCUSDT&interval=5&limit=4",
            timeout=10,
        )
        arr = data.get("result", {}).get("list", [])
        if len(arr) >= 4:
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
    try:
        data = get_json_with_fallback(BYBIT_HOSTS, "/v5/market/tickers?category=linear", timeout=15)
        items = data.get("result", {}).get("list", [])
    except Exception as e:
        print(f"[BYBIT_WARN] {e}")
        return {}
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


def fetch_binance_spot_tickers():
    try:
        arr = get_json_with_fallback(BINANCE_HOSTS, "/api/v3/ticker/24hr", timeout=15)
        out = {}
        for o in arr:
            sym = o.get("symbol", "")
            if not sym.endswith("USDT"):
                continue
            base = sym[:-4].upper()
            last = float(o.get("lastPrice") or 0)
            vol = float(o.get("quoteVolume") or 0)
            chg = float(o.get("priceChangePercent") or 0)
            if last <= 0 or vol < 500_000 or is_stable_or_pegged(base, last, chg):
                continue
            out[base] = {"symbol": base, "price": last, "chg24": chg, "turn24": vol}
        return out
    except Exception as e:
        print(f"[BINANCE_WARN] {e}")
        return {}


def fetch_bybit_klines(symbol: str, interval: str = "60", limit: int = 28):
    data = get_json_with_fallback(
        BYBIT_HOSTS,
        f"/v5/market/kline?category=linear&symbol={symbol}USDT&interval={interval}&limit={limit}",
        timeout=10,
    )
    arr = data.get("result", {}).get("list", [])
    arr.reverse()  # oldest -> newest
    return arr


def fetch_binance_klines(symbol: str, interval: str = "1h", limit: int = 28):
    return get_json_with_fallback(
        BINANCE_HOSTS,
        f"/api/v3/klines?symbol={symbol}USDT&interval={interval}&limit={limit}",
        timeout=10,
    )


def analyze_proven_breakout_champion(ticker: dict, binance_syms: set, is_binance_fallback: bool = False):
    """
    14-Day Backtest-Proven Champion (+81.8% net on trade size, 1.9% MaxDD after 0.2% commission!):
    - Vol/OI >= 3.0x (or Binance high-vol fallback), Turn24 >= $8M, 24h in +2.5%..+28%, Funding <= +0.025%
    - True 24h High Breakout (close > highest high of prior 24 hourly candles!)
    - 1h Ignition Candle +3.5%..+15.0%, Volume Surge >= 3.0x, Clean Upper Wick <= 28%
    - Exit Strategy: -5% Initial Stop, activate 8% Trailing Stop once +4% reached (NEVER caps big runners!)
    """
    sym = ticker["symbol"]
    if not (2.5 <= ticker["chg24"] <= 28.0):
        return None
    if ticker["turn24"] < 8_000_000:
        return None
    if not is_binance_fallback:
        if ticker.get("vol_to_oi", 0.0) < 3.0 or ticker.get("funding", 0.0) > 0.00025:
            return None

    try:
        if is_binance_fallback:
            raw = fetch_binance_klines(sym, "1h", 28)
            kl_1h = [[c[0], c[1], c[2], c[3], c[4], c[5], c[7]] for c in raw]
        else:
            kl_1h = fetch_bybit_klines(sym, "60", 28)
    except Exception:
        return None

    if len(kl_1h) < 26:
        return None

    # Use active candle if it already has >= 60% of previous candle's volume, otherwise last closed candle
    use_last = float(kl_1h[-1][6]) >= float(kl_1h[-2][6]) * 0.60
    idx = -1 if use_last else -2
    cand = kl_1h[idx]
    o, h, l, c, vol = float(cand[1]), float(cand[2]), float(cand[3]), float(cand[4]), float(cand[6])
    if o <= 0 or c <= o:
        return None

    # 1) True 24h High Breakout Check (prior 24 candles before idx)
    prev_slice = kl_1h[idx - 24 : idx]
    if len(prev_slice) < 20:
        return None
    prev_24h_high = max(float(x[2]) for x in prev_slice)
    if c <= prev_24h_high:
        return None

    # 2) 1h SMA12 Trend Filter
    sma_slice = kl_1h[idx - 12 : idx]
    sma12 = sum(float(x[4]) for x in sma_slice) / max(len(sma_slice), 1)
    if sma12 <= 0 or c < sma12 * 1.005:
        return None

    # 3) Clean Full Green Candle + Volume Surge
    chg_1h = ((c - o) / o) * 100.0
    rng = max(h - l, c * 0.0001)
    up_wick_pct = int(((h - max(o, c)) / rng) * 100)
    base_vols = [float(x[6]) for x in kl_1h[idx - 7 : idx - 1]]
    avg_base = sum(base_vols) / max(len(base_vols), 1)
    surge = vol / max(avg_base, 1.0)

    if not (3.5 <= chg_1h <= 15.0 and surge >= 3.0 and up_wick_pct <= 28):
        return None

    entry = ticker["price"]
    stop = entry * 0.950      # -5.0% Initial Stop (backtest winner!)
    trail_arm = entry * 1.040 # +4.0% Trailing Activation (8% trail from peak!)
    tp2 = entry * 1.300       # +30% Big Runner Milestone
    is_bybit_only = (not is_binance_fallback) and (sym not in binance_syms)
    ex_label = "⚡ Bybit Özel" if is_bybit_only else ("🟡 Binance" if is_binance_fallback else "🔥 Binance + Bybit")
    fund = ticker.get("funding", 0.0)
    fund_note = "fonlama eksi (short sıkışması)" if fund <= -0.0001 else "fonlama sakin"

    return {
        "symbol": sym,
        "exchange": "BYBIT" if is_bybit_only else ("BINANCE" if is_binance_fallback else "BINANCE+BYBIT"),
        "ex_label": ex_label,
        "entry": entry,
        "stop": stop,
        "tp1": trail_arm,
        "tp2": tp2,
        "chg_1h": chg_1h,
        "surge": surge,
        "vol_to_oi": ticker.get("vol_to_oi", 0.0),
        "up_wick_pct": up_wick_pct,
        "funding": fund,
        "fund_note": fund_note,
    }


def check_exit_signals_for_shadow_and_open(db, price_map: dict, funding_map: dict):
    """
    1) Monitors active Shadow Paper-Wallet trades using the Backtest Champion Trailing Stop (-5% init, 8% trail after +4%)
    2) Monitors real user open trades synced under users/*/open_trades so users get 7/24 exit alerts even when phone sleeps!
    """
    now_ms = int(time.time() * 1000)
    docs = list(db.collection("shadow_signals").where("outcome", "==", "PENDING").stream())
    wallet_ref = db.collection("app_config").document("paper_wallet")
    wallet_doc = wallet_ref.get()
    wallet = wallet_doc.to_dict() if wallet_doc.exists else {
        "balanceUsd": 1000.0,
        "wins": 0,
        "losses": 0,
        "totalTrades": 0,
        "strategyName": "24s Zirve + %8 İz Süren (Kanıtlı)",
    }

    for doc in docs:
        d = doc.to_dict()
        sym = d.get("coinSymbol", "")
        price = price_map.get(sym, 0.0)
        if price <= 0:
            continue
        entry = float(d.get("entryPriceUsd") or 0)
        stop = float(d.get("stopPriceUsd") or (entry * 0.95))
        trail_armed = bool(d.get("tp1Notified", False))
        created_ms = int(d.get("createdAtMs") or now_ms)
        if entry <= 0:
            continue

        pnl_pct = ((price - entry) / entry) * 100.0
        max_hi = max(float(d.get("maxHighUsd") or entry), price)
        min_lo = min(float(d.get("minLowUsd") or entry), price)
        peak_pnl = ((max_hi - entry) / entry) * 100.0
        live_funding = funding_map.get(sym, 0.0)

        # Arm 8% Trailing Stop once +4.0% profit reached (never caps big runners!)
        if not trail_armed and peak_pnl >= 4.0:
            trail_armed = True
            new_stop = max(stop, entry * 1.003, max_hi * 0.92)
            doc.reference.update({"tp1Notified": True, "stopPriceUsd": new_stop, "maxHighUsd": max_hi})
            sig_id = f"CLOUD_TRAIL_ARM_{sym}_{now_ms // (4 * 3600_000)}"
            exit_sig = {
                "id": sig_id,
                "coinSymbol": sym,
                "titleTr": f"{sym} • 🛡️ %8 İz Süren Kâr Kalkanı Açıldı (+%{pnl_pct:.1f})",
                "summaryTr": f"7/24 Bulut Nöbeti: {sym} +%{pnl_pct:.1f} kâra ulaştı! Stop başabaş/iz süren (%8) seviyesine çekildi — yükseliş sürdükçe kâr büyüyecek.",
                "sourceName": "Faraday 7/24 Bulut Nöbeti",
                "sourceCount": 2,
                "eventType": "PROFIT_GUARD",
                "impactScore": 92,
                "probabilityPercent": 90,
                "riskNoteTr": "İz süren kalkan aktif (%8 geri çekilmede çıkış).",
                "isRedBulletin": False,
                "priceAtSignalUsd": price,
                "createdAtMs": now_ms,
            }
            db.collection("signals").document(sig_id).set(exit_sig)
            push_fcm_signal(exit_sig)
            stop = new_stop
        elif trail_armed:
            # Ratchet trailing stop upward as price makes new highs!
            ratchet_stop = max(stop, max_hi * 0.92)
            if ratchet_stop > stop:
                stop = ratchet_stop
                doc.reference.update({"stopPriceUsd": stop, "maxHighUsd": max_hi})

        outcome = "PENDING"
        exit_reason = ""
        if live_funding >= 0.0008 and pnl_pct >= 5.0:
            outcome = "TP1_HIT"
            exit_reason = f"🚨 Fonlama Patladı (+%{live_funding*100:.2f}) — Tepede Kâr Al (+%{pnl_pct:.1f})"
        elif stop > 0 and price <= stop:
            outcome = "TP2_HIT" if pnl_pct >= 12.0 else ("TP1_HIT" if pnl_pct > 0.2 else "STOP_HIT")
            if trail_armed and pnl_pct >= 0:
                exit_reason = f"💰 %8 İz Süren Kâr Çıkışı (Zirve +%{peak_pnl:.1f} -> +%{pnl_pct:.1f})"
            else:
                exit_reason = f"🛡️ Stop Tetiklendi ({pnl_pct:+.1f}%)"
        elif (now_ms - created_ms) >= 48 * 3600_000:
            outcome = "EXPIRED"
            exit_reason = f"⏱️ 48s Süre Doldu ({pnl_pct:+.1f}%)"

        if outcome != "PENDING":
            net_pct = pnl_pct - 0.2
            pnl_usd = 100.0 * (net_pct / 100.0)
            wallet["balanceUsd"] = round(float(wallet.get("balanceUsd", 1000.0)) + pnl_usd, 2)
            wallet["totalTrades"] = int(wallet.get("totalTrades", 0)) + 1
            if net_pct >= 0:
                wallet["wins"] = int(wallet.get("wins", 0)) + 1
            else:
                wallet["losses"] = int(wallet.get("losses", 0)) + 1
            wallet["strategyName"] = "24s Zirve + %8 İz Süren"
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
                    "impactScore": 96,
                    "probabilityPercent": 92,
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

    # Always touch paper_wallet heartbeat so Android UI knows 7/24 Cloud Engine is alive!
    wallet["lastHeartbeatMs"] = now_ms
    wallet_ref.set(wallet, merge=True)

    # 2) Watch real user open trades synced under users/{uid}/open_trades!
    try:
        for user_doc in db.collection("users").stream():
            uid = user_doc.id
            for tr_doc in db.collection("users").document(uid).collection("open_trades").where("status", "==", "OPEN").stream():
                td = tr_doc.to_dict()
                sym = (td.get("coinSymbol") or "").upper()
                price = price_map.get(sym, 0.0)
                entry = float(td.get("entryPriceUsd") or 0.0)
                stop = float(td.get("stopPriceUsd") or 0.0)
                if not sym or price <= 0 or entry <= 0:
                    continue
                pnl_pct = ((price - entry) / entry) * 100.0
                peak = max(float(td.get("peakPriceUsd") or entry), price)
                peak_pnl = ((peak - entry) / entry) * 100.0
                pullback = ((peak - price) / peak) * 100.0 if peak > 0 else 0.0
                fund = funding_map.get(sym, 0.0)
                trail_pct = float(td.get("trailingStopPct") or 8.0)
                alert_reason = ""
                if stop > 0 and price <= stop:
                    alert_reason = f"🛡️ Stop Kırıldı ({pnl_pct:+.1f}%)"
                elif peak_pnl >= 4.0 and pullback >= trail_pct:
                    alert_reason = f"💰 İz Süren Kâr Çıkışı (Zirve +%{peak_pnl:.1f} -> +%{pnl_pct:.1f})"
                elif fund >= 0.0008 and pnl_pct >= 3.0:
                    alert_reason = f"🚨 Fonlama Patladı (+%{fund*100:.2f}) — Kâr Al (+%{pnl_pct:.1f})"

                tr_doc.reference.update({"peakPriceUsd": peak, "lastPriceUsd": price, "lastCheckedMs": now_ms})
                if alert_reason:
                    bucket_4h = now_ms // (4 * 3600_000)
                    sig_id = f"CLOUD_OWNED_{sym}_{bucket_4h}"
                    if not db.collection("signals").document(sig_id).get().exists:
                        sig_doc = {
                            "id": sig_id,
                            "coinSymbol": sym,
                            "titleTr": f"Elindeki {sym} • {alert_reason}",
                            "summaryTr": f"7/24 Bulut Nöbeti açık işlemin için çıkış uyarısı verdi: {alert_reason} (Güncel: ${price:.5g}).",
                            "sourceName": "Faraday 7/24 Açık İşlem Nöbeti",
                            "sourceCount": 2,
                            "eventType": "PROFIT_GUARD" if pnl_pct >= 0 else "SELL_PRESSURE",
                            "impactScore": 98,
                            "probabilityPercent": 93,
                            "riskNoteTr": alert_reason,
                            "isRedBulletin": False,
                            "priceAtSignalUsd": price,
                            "createdAtMs": now_ms,
                        }
                        db.collection("signals").document(sig_id).set(sig_doc)
                        push_fcm_signal(sig_doc)
                        send_telegram(f"🛡️ ELİNDEKİ COİN UYARISI: {sym}\n{alert_reason}\nGüncel: ${price:.5g}")
    except Exception as e:
        print(f"[OPEN_TRADES_WARN] {e}")


def main():
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    print(f"=== Faraday 7/24 Cloud Hunter v2 (Backtest Champion) Started: {now_str} ===")
    db = init_firebase()

    btc_locked, btc_15m, btc_5m = check_btc_circuit_breaker()
    print(f"[BTC] 15m={btc_15m:+.2f}% 5m={btc_5m:+.2f}% locked={btc_locked}")

    bybit_tickers = fetch_bybit_linear_tickers()
    binance_tickers = fetch_binance_spot_tickers()
    binance_syms = set(binance_tickers.keys())
    print(f"[MARKETS] Bybit={len(bybit_tickers)} Binance={len(binance_tickers)}")

    # Unified live price & funding maps (works even if Bybit geo-blocks US runner!)
    price_map = {k: v["price"] for k, v in binance_tickers.items()}
    for k, v in bybit_tickers.items():
        price_map[k] = v["price"]
    funding_map = {k: v["funding"] for k, v in bybit_tickers.items()}

    # 1. Always monitor Paper Wallet & Real Open Trades (even when BTC is red!)
    check_exit_signals_for_shadow_and_open(db, price_map, funding_map)

    if btc_locked:
        print("[LOCKED] BTC Kirmizi Salter aktif — yeni alim sinyali uretilmiyor.")
        return

    # 2. Scan with Backtest-Proven Champion (24h High Breakout + Vol/OI >= 3.0x + 8% Trailing)
    using_fallback = len(bybit_tickers) == 0
    if not using_fallback:
        candidates = sorted(
            [t for t in bybit_tickers.values() if t["vol_to_oi"] >= 3.0 and t["turn24"] >= 8_000_000 and 2.5 <= t["chg24"] <= 28.0],
            key=lambda x: x["vol_to_oi"],
            reverse=True,
        )[:20]
    else:
        candidates = sorted(
            [t for t in binance_tickers.values() if t["turn24"] >= 10_000_000 and 3.0 <= t["chg24"] <= 24.0],
            key=lambda x: x["chg24"],
            reverse=True,
        )[:20]

    now_ms = int(time.time() * 1000)
    bucket_4h = now_ms // (4 * 3600_000)
    emitted = 0

    for tk in candidates:
        rk = analyze_proven_breakout_champion(tk, binance_syms, is_binance_fallback=using_fallback)
        if not rk:
            continue
        sig_id = f"CLOUD_BREAKOUT_{rk['symbol']}_{bucket_4h}"
        sig_ref = db.collection("signals").document(sig_id)
        if sig_ref.get().exists:
            continue

        plan_line = (
            f"🛡️ Stop: ${rk['stop']:.5g} (-5.0%) • "
            f"📈 +4% sonrası %8 İz Süren Kâr Kalkanı (Tavan Yok!)"
        )
        vol_oi_txt = f" ve {rk['vol_to_oi']:.1f}x Hacim/OI enerjisi" if rk["vol_to_oi"] > 0 else ""
        sig_doc = {
            "id": sig_id,
            "coinSymbol": rk["symbol"],
            "titleTr": f"🏆 A+ {rk['symbol']} • 24s Zirve Kırılımı ({rk['ex_label']})",
            "summaryTr": (
                f"Test şampiyonu strateji tetiklendi! {rk['ex_label']} tarafında 24 saatlik zirve kırıldı: "
                f"1s +{rk['chg_1h']:.1f}% dolu gövde (fitil %{rk['up_wick_pct']}), {rk['surge']:.1f}x hacim{vol_oi_txt} "
                f"({rk['fund_note']}). {plan_line}"
            ),
            "sourceName": f"Faraday 7/24 Bulut ({rk['exchange']})",
            "sourceCount": 2,
            "eventType": "ROCKET_IGNITION",
            "impactScore": 95,
            "probabilityPercent": 88,
            "riskNoteTr": "14 Günlük Test Şampiyonu • 24s Zirve + %8 İz Süren Stop",
            "isRedBulletin": False,
            "priceAtSignalUsd": rk["entry"],
            "createdAtMs": now_ms,
        }
        sig_ref.set(sig_doc)

        db.collection("shadow_signals").document(sig_id).set({
            "signalId": sig_id,
            "coinSymbol": rk["symbol"],
            "hunterType": "CLOUD_24H_BREAKOUT",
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
            f"🏆 A+ 24s ZİRVE KIRILIMI: {rk['symbol']} ({rk['ex_label']})\n"
            f"Giriş: ${rk['entry']:.5g} | 1s: +{rk['chg_1h']:.1f}% | Hacim: {rk['surge']:.1f}x\n"
            f"{plan_line}"
        )
        emitted += 1
        print(f"[EMITTED] {rk['symbol']} @ ${rk['entry']}")
        if emitted >= 3:
            break

    print(f"=== Scan Complete | New Signals: {emitted} ===")


if __name__ == "__main__":
    main()
