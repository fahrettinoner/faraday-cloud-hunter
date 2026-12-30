import requests

HTTP_HEADERS = {"User-Agent": "FaradayBacktest/1.0"}
STABLES = {"USDT", "USDC", "USD1", "FDUSD", "TUSD", "USDE", "DAI", "EUR"}


def run_backtest(days: int = 14, max_coins: int = 35):
    """
    Runs a realistic historical backtest of Faraday's Calibrated Rocket Ignition Strategy
    over real Bybit 1h candles (including 0.2% round-trip commission, -3% Stop, +5% TP1 breakeven, +10.5% TP2).
    """
    r = requests.get("https://api.bybit.com/v5/market/tickers?category=linear", headers=HTTP_HEADERS, timeout=15)
    tickers = [
        o for o in r.json().get("result", {}).get("list", [])
        if o.get("symbol", "").endswith("USDT")
        and o["symbol"][:-4].upper() not in STABLES
        and float(o.get("turnover24h") or 0) >= 12_000_000
    ]
    tickers.sort(key=lambda x: float(x.get("turnover24h") or 0), reverse=True)
    selected = [o["symbol"][:-4].upper() for o in tickers[:max_coins]]

    limit = min(days * 24, 360)
    balance = 1000.0
    wins = 0
    losses = 0
    breakevens = 0
    total_trades = 0
    fee_pct = 0.20

    for sym in selected:
        try:
            kr = requests.get(
                f"https://api.bybit.com/v5/market/kline?category=linear&symbol={sym}USDT&interval=60&limit={limit}",
                headers=HTTP_HEADERS,
                timeout=10,
            )
            kl = kr.json().get("result", {}).get("list", [])
            kl.reverse()
            if len(kl) < 30:
                continue
            i = 15
            while i < len(kl) - 18:
                closes12 = [float(x[4]) for x in kl[i - 12:i]]
                sma12 = sum(closes12) / 12.0
                o, h, l, c, vol = float(kl[i][1]), float(kl[i][2]), float(kl[i][3]), float(kl[i][4]), float(kl[i][6])
                if o <= 0 or c <= o or c < sma12 * 1.005:
                    i += 1
                    continue
                chg = ((c - o) / o) * 100.0
                rng = max(h - l, c * 0.0001)
                up_wick = ((h - max(o, c)) / rng) * 100.0
                avg_v = sum(float(x[6]) for x in kl[i - 7:i - 1]) / 6.0
                surge = vol / max(avg_v, 1.0)

                if 2.5 <= chg <= 13.5 and surge >= 2.5 and up_wick <= 32.0:
                    entry = c
                    stop = entry * 0.970
                    tp1 = entry * 1.050
                    tp2 = entry * 1.105
                    tp1_hit = False
                    net_pct = 0.0
                    exit_step = i + 18
                    for j in range(i + 1, min(i + 19, len(kl))):
                        jh, jl, jc = float(kl[j][2]), float(kl[j][3]), float(kl[j][4])
                        if not tp1_hit and jl <= stop:
                            net_pct = -3.0 - fee_pct
                            exit_step = j
                            break
                        if not tp1_hit and jh >= tp1:
                            tp1_hit = True
                            stop = entry * 1.003
                        if tp1_hit and jh >= tp2:
                            net_pct = (0.5 * 5.0 + 0.5 * 10.5) - fee_pct
                            exit_step = j
                            break
                        if tp1_hit and jl <= stop:
                            net_pct = (0.5 * 5.0 + 0.5 * 0.3) - fee_pct
                            exit_step = j
                            break
                    else:
                        final_c = float(kl[min(i + 18, len(kl) - 1)][4])
                        rem_pct = ((final_c - entry) / entry) * 100.0
                        net_pct = (0.5 * 5.0 + 0.5 * rem_pct - fee_pct) if tp1_hit else (rem_pct - fee_pct)

                    total_trades += 1
                    balance += 100.0 * (net_pct / 100.0)
                    if net_pct > 0.5:
                        wins += 1
                    elif net_pct < -0.5:
                        losses += 1
                    else:
                        breakevens += 1
                    i = exit_step + 4
                else:
                    i += 1
        except Exception:
            continue

    win_rate = (wins / total_trades * 100.0) if total_trades else 0.0
    print("==========================================")
    print(f"FARADAY 14-GUNLUK GERCEK BACKTEST SONUCU ({len(selected)} Coin)")
    print(f"Toplam Islem : {total_trades}")
    print(f"Kar / Zarar  : {wins} Kar | {losses} Zarar | {breakevens} Basabas")
    print(f"Isabet Orani : %{win_rate:.1f}")
    print(f"Baslangic    : $1000.00 ($100 sabit islem)")
    print(f"Bitis Bakiye : ${balance:.2f} (Net {balance - 1000.0:+.2f}$)")
    print("==========================================")


if __name__ == "__main__":
    run_backtest()
