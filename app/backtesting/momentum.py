"""Günlük göreceli güç (kesitsel momentum) backtest'i — 12.12, araştırma.

Kural (önceden yazıldı, sonuçlara bakmadan):
  * Her pazartesi 00:00 UTC yeniden dengeleme. Sıralama: son `lookback` günün getirisi
    (sinyal günü hariç: t-1 kapanışına kadar; ileriye bakma yok).
  * En güçlü `top_n` coinde LONG, en zayıf `top_n` coinde SHORT (long_short) ya da yalnız LONG ve
    yalnızca BTC kapanışı 50 günlük ortalamanın üstündeyken (long_only_btc).
  * Pozisyon büyüklüğü: volatiliteye göre eşit risk; her pozisyonun 20 günlük günlük oynaklığı ×
    nominal = sermaye × `risk_per_pos` (aşırı oynak coinler küçülür). Toplam nominal en fazla
    sermaye × `max_gross`.
  * Felaket stopu: pozisyon giriş fiyatından %`stop_pct` ters giderse o günün kapanışından kapanır.
  * Maliyet: her giriş ve çıkışta taker komisyonu + kayma. Fonlama ücreti modellenmedi (sınırlama).
Her "işlem" bir pozisyon-haftasıdır.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timezone

DAY = 86_400_000


@dataclass
class MomentumParams:
    lookback: int = 28
    top_n: int = 3
    variant: str = "long_short"        # long_short | long_only_btc
    risk_per_pos: float = 0.01         # sermayenin %1'i × günlük oynaklık kadar
    max_gross: float = 2.0
    stop_pct: float = 15.0
    fee_pct: float = 0.055
    slippage_pct: float = 0.03
    start_capital: float = 200.0
    vol_window: int = 20


def _weekday(ms: int) -> int:
    return datetime.fromtimestamp(ms / 1000, timezone.utc).weekday()


def run_momentum(closes: dict[str, dict[int, float]], btc: dict[int, float], p: MomentumParams,
                 start_ms: int, end_ms: int) -> dict:
    """closes: sembol → {gün başlangıcı ms: kapanış}. Değerlendirme [start_ms, end_ms)."""
    days = sorted({d for c in closes.values() for d in c if start_ms <= d < end_ms})
    btc_days = sorted(btc)
    equity, cap = [], p.start_capital
    trades: list[dict] = []
    open_pos: list[dict] = []
    cost = (p.fee_pct + p.slippage_pct) / 100

    def close_pos(pos, px, day, reason):
        nonlocal cap
        d = 1 if pos["long"] else -1
        gross = (px / pos["entry"] - 1) * d * pos["notional"]
        fees = pos["notional"] * cost + pos["notional"] * (px / pos["entry"]) * cost
        net = gross - fees
        cap += net
        trades.append({"symbol": pos["symbol"], "long": pos["long"], "entry_day": pos["day"], "exit_day": day,
                       "net": net, "gross": gross, "fees": fees, "reason": reason, "notional": pos["notional"]})

    for day in days:
        # 1) günlük kapanışta felaket stopu (pazartesi değil: o gün pozisyonlar pazar kapanışından kapanır)
        for pos in list(open_pos) if _weekday(day) != 0 else []:
            px = closes[pos["symbol"]].get(day)
            if px is None:
                continue
            move = (px / pos["entry"] - 1) * 100 * (1 if pos["long"] else -1)
            if move <= -p.stop_pct:
                close_pos(pos, px, day, "stop")
                open_pos.remove(pos)
        # 2) pazartesi: hepsini kapat, yeniden sırala (sinyal: önceki günün kapanışına kadar)
        if _weekday(day) == 0:
            for pos in list(open_pos):
                px = closes[pos["symbol"]].get(day - DAY) or closes[pos["symbol"]].get(day)
                if px is not None:
                    close_pos(pos, px, day, "haftalik")
            open_pos = []
            ref = day - DAY                       # pazar kapanışı = pazartesi açılışı yaklaşık
            ranks = []
            for sym, c in closes.items():
                now, past = c.get(ref), c.get(ref - p.lookback * DAY)
                hist = [c.get(ref - k * DAY) for k in range(p.vol_window + 1)]
                if now is None or past is None or any(h is None for h in hist):
                    continue
                rets = [hist[k] / hist[k + 1] - 1 for k in range(p.vol_window)]
                m = sum(rets) / len(rets)
                vol = math.sqrt(sum((r - m) ** 2 for r in rets) / (len(rets) - 1))
                if vol <= 0:
                    continue
                ranks.append((now / past - 1, sym, vol, now))
            if len(ranks) < 2 * p.top_n:
                equity.append((day, cap))
                continue
            ranks.sort()
            picks = [(True, r) for r in ranks[-p.top_n:]]
            if p.variant == "long_short":
                picks += [(False, r) for r in ranks[:p.top_n]]
            elif p.variant == "long_only_btc":
                bref = [b for b in btc_days if b <= ref][-50:]
                if len(bref) < 50 or btc[bref[-1]] <= sum(btc[b] for b in bref) / 50:
                    picks = []
            sizes = [cap * p.risk_per_pos / r[2] for _, r in picks]
            gross = sum(sizes)
            scale = min(1.0, cap * p.max_gross / gross) if gross > 0 else 0
            for (long, r), n in zip(picks, sizes):
                open_pos.append({"symbol": r[1], "long": long, "entry": r[3], "notional": n * scale, "day": day})
        # 3) gün sonu özsermaye (açık pozisyonlar piyasa fiyatıyla)
        unreal = 0.0
        for pos in open_pos:
            px = closes[pos["symbol"]].get(day)
            if px is not None:
                unreal += (px / pos["entry"] - 1) * (1 if pos["long"] else -1) * pos["notional"]
        equity.append((day, cap + unreal))
    if days:
        last = days[-1]
        for pos in open_pos:
            px = closes[pos["symbol"]].get(last)
            if px is not None:
                close_pos(pos, px, last, "donem_sonu")
    return {"summary": _summ(trades, equity, p.start_capital, cap), "quarters": _quarters(trades, start_ms, end_ms),
            "by_side": {side: _summ([t for t in trades if t["long"] == (side == "long")], [], p.start_capital, None)
                        for side in ("long", "short")},
            "btc_buy_hold_pct": _bh(btc, start_ms, end_ms)}


def _summ(trades, equity, start, final) -> dict:
    n = len(trades)
    wins = [t["net"] for t in trades if t["net"] > 0]
    losses = [t["net"] for t in trades if t["net"] <= 0]
    gl = -sum(losses)
    out = {"trades": n, "net_profit": round(sum(t["net"] for t in trades), 4),
           "fees": round(sum(t["fees"] for t in trades), 4),
           "win_rate_pct": round(len(wins) / n * 100, 2) if n else None,
           "profit_factor": round(sum(wins) / gl, 3) if gl > 0 else None}
    if equity:
        peak, dd = start, 0.0
        for _, v in equity:
            peak = max(peak, v)
            dd = max(dd, (peak - v) / peak * 100 if peak > 0 else 0)
        out["max_drawdown_pct"] = round(dd, 2)
        out["return_pct"] = round(((final if final is not None else start) / start - 1) * 100, 2)
    return out


def _quarters(trades, start_ms, end_ms, n=None) -> list[dict]:
    span = 91 * DAY
    out = []
    t = end_ms
    while t - span >= start_ms - DAY:
        q = [x for x in trades if t - span <= x["exit_day"] < t]
        s = _summ(q, [], 0, None)
        s["from"] = datetime.fromtimestamp((t - span) / 1000, timezone.utc).date().isoformat()
        s["to"] = datetime.fromtimestamp(t / 1000, timezone.utc).date().isoformat()
        out.append(s)
        t -= span
    return out          # en yeni çeyrek önce


def _bh(btc, start_ms, end_ms):
    ds = [d for d in sorted(btc) if start_ms <= d < end_ms]
    return round((btc[ds[-1]] / btc[ds[0]] - 1) * 100, 2) if len(ds) > 1 else None
