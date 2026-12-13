"""오더블록(OB) + 구조 돌파(BOS) 매매법 백테스트.

규칙 (눈으로 긋는 OB/BOS를 숫자로 정리한 것):
  1. 1시간봉 고점/저점 = 좌우 3봉보다 높은/낮은 봉 (3봉 뒤에 확정)
  2. 1시간봉 종가가 직전 고점을 넘으면 상승 BOS → 상승 직전의 마지막 음봉 = 상승 OB
     (숏은 정확히 반대: 직전 저점 하향 돌파 → 하락 직전 마지막 양봉 = 하락 OB)
  3. 가격이 1시간봉 OB 구역에 들어오면 5분봉 감시 시작 (최대 24시간)
  4. 5분봉에서 직전 고점을 종가로 돌파(5분 BOS) → 그 직전 마지막 음봉 = 5분 OB
     5분 OB가 1시간 OB와 겹쳐야 함
  5. 5분 OB 위쪽 끝에 지정가 매수 (3시간 안에 안 닿으면 취소)
  6. 손절 = 5분 OB 아래 (+여유 0.05%), 익절 = 1시간봉 직전 고점(유동성)
     손익비 2 미만이면 진입 안 함
  7. 1시간 OB는 종가가 구역 밖으로 마감하거나 5일이 지나면 폐기, 한 번 체결되면 사용 끝

수수료: 지정가 0.02% (진입·익절), 시장가 0.05% + 미끄러짐 0.05% (손절·시간청산)
결과는 R 단위 (손절 1번 = -1R).

서버 실행:  python3 ob_backtest.py            (상위 30종목, 약 75일)
           python3 ob_backtest.py --top 10 --days 30
"""
import argparse
import json
import os
import time

import binance_alert as ba
import autotrade as at

CFG = {
    "pivot": 3,              # 고점/저점 판단: 좌우 3봉
    "htf_ob_life_h": 120,    # 1시간 OB 유효기간 (5일)
    "watch_bars": 288,       # 터치 후 5분봉 감시 시간 (24시간)
    "limit_bars": 36,        # 지정가 대기 (3시간)
    "hold_bars": 576,        # 최대 보유 (48시간)
    "min_rr": 2.0,           # 최소 손익비
    "fixed_rr": None,        # 숫자를 넣으면 익절을 그 손익비로 고정 (비교용)
    "sl_buf": 0.0005,        # 손절 여유 0.05%
    "min_stop_pct": 0.002,   # 손절폭 최소 0.2%
    "max_stop_pct": 0.05,    # 손절폭 최대 5%
    "maker": 0.0002, "taker": 0.0005, "slip": 0.0005,
}

H1 = 3600_000
M5 = 300_000


def _bars(kl, neg):
    """(open_time, o, h, l, c). neg=True면 가격을 뒤집어서 숏 규칙을 롱 규칙으로 계산."""
    out = []
    for k in kl:
        t, o, h, l, c = int(k[0]), float(k[1]), float(k[2]), float(k[3]), float(k[4])
        out.append((t, -o, -l, -h, -c) if neg else (t, o, h, l, c))
    return out


def pivots(b, L):
    n = len(b)
    ph, pl = [False] * n, [False] * n
    for i in range(L, n - L):
        h, l = b[i][2], b[i][3]
        if all(h > b[j][2] for j in range(i - L, i)) and all(h >= b[j][2] for j in range(i + 1, i + L + 1)):
            ph[i] = True
        if all(l < b[j][3] for j in range(i - L, i)) and all(l <= b[j][3] for j in range(i + 1, i + L + 1)):
            pl[i] = True
    return ph, pl


def htf_obs(h1, cfg):
    """1시간봉 상승 BOS와 그 OB 목록."""
    L = cfg["pivot"]
    ph, pl = pivots(h1, L)
    n = len(h1)
    obs = []
    sh = sl_ = None          # (idx, price) 확정된 마지막 고점/저점
    sh_broken = True
    for t in range(n):
        k = t - L            # t봉 마감 시 확정되는 피벗
        if k >= 0:
            if ph[k]:
                sh, sh_broken = (k, h1[k][2]), False
            if pl[k]:
                sl_ = (k, h1[k][3])
        if sh and not sh_broken and h1[t][4] > sh[1]:
            sh_broken = True
            seg = range(sh[0] + 1, t + 1)
            m = min(seg, key=lambda j: h1[j][3])                 # 상승 직전 최저점
            ob = None
            for j in range(m, max(m - 10, 0), -1):               # 그 근처 마지막 음봉
                if h1[j][4] < h1[j][1]:
                    ob = j
                    break
            if ob is None:
                continue
            lo, hi = h1[ob][3], h1[ob][2]
            start = h1[t][0] + H1                                # BOS 봉 마감 후부터 유효
            end = start + cfg["htf_ob_life_h"] * H1
            for u in range(t + 1, n):                            # 무효화: 종가가 OB 아래 마감 / 하락 BOS
                if h1[u][0] + H1 > end:
                    break
                if h1[u][4] < lo or (sl_ and h1[u][4] < sl_[1] and sl_[0] > ob):
                    end = h1[u][0] + H1
                    break
            obs.append({"lo": lo, "hi": hi, "start": start, "end": end,
                        "bos_i": t, "used": False})
    return obs


def target_at(h1, ob, now_ms):
    """익절 목표 = BOS 이후 지금까지 1시간봉 최고가 (되돌림 전 고점 = 유동성)."""
    best = None
    for j in range(ob["bos_i"], len(h1)):
        if h1[j][0] + H1 > now_ms:
            break
        best = h1[j][2] if best is None else max(best, h1[j][2])
    return best


def run_side(kl1h, kl5m, cfg, neg):
    h1, m5 = _bars(kl1h, neg), _bars(kl5m, neg)
    obs = htf_obs(h1, cfg)
    L = cfg["pivot"]
    ph5, _ = pivots(m5, L)
    n = len(m5)
    lastph, cur = [-1] * n, -1          # i봉 마감 시점에 확정된 가장 최근 5분 고점
    for k in range(n):
        if k - L >= 0 and ph5[k - L]:
            cur = k - L
        lastph[k] = cur
    trades = []
    i = L
    state, ob, w_end, last_sh_used = "idle", None, 0, -1
    pend = None
    while i < n:
        t, o, h, l, c = m5[i]
        if state == "idle":
            for cand in obs:
                if not cand["used"] and cand["start"] <= t < cand["end"] and l <= cand["hi"] and c >= cand["lo"]:
                    ob, state, w_start = cand, "watch", i
                    w_end = min(i + cfg["watch_bars"], n)
                    break
            i += 1
            continue

        if state == "watch":
            if i >= w_end or t >= ob["end"]:
                state = "idle"
                i += 1
                continue
            # 가장 최근 확정된 5분 고점 (터치 3시간 전 이후)
            sh = lastph[i] if lastph[i] >= w_start - 36 else None
            if sh is not None and sh != last_sh_used and c > m5[sh][2]:
                last_sh_used = sh
                m = min(range(sh, i + 1), key=lambda j: m5[j][3])
                lob = None
                for j in range(m, max(m - 10, sh) - 1, -1):
                    if m5[j][4] < m5[j][1]:
                        lob = j
                        break
                if lob is not None:
                    e_lo, e_hi = m5[lob][3], m5[lob][2]
                    if e_lo <= ob["hi"] and e_hi >= ob["lo"]:            # 1시간 OB와 겹침
                        entry = e_hi
                        mag = abs(entry)
                        sl = e_lo - cfg["sl_buf"] * mag
                        dist = max(entry - sl, cfg["min_stop_pct"] * mag)
                        sl = entry - dist
                        tgt = target_at(h1, ob, t + M5)
                        if (tgt is not None and dist <= cfg["max_stop_pct"] * mag
                                and (tgt - entry) / dist >= cfg["min_rr"] and c < tgt):
                            if cfg.get("fixed_rr"):
                                tgt = entry + cfg["fixed_rr"] * dist
                            pend = {"entry": entry, "sl": sl, "tp": tgt, "dist": dist,
                                    "exp": i + cfg["limit_bars"], "rr": (tgt - entry) / dist}
                            state = "pending"
            i += 1
            continue

        if state == "pending":
            if h >= pend["tp"] or i > pend["exp"]:                  # 목표 먼저 도달 / 시간 초과 → 취소
                state = "watch" if i < w_end else "idle"
                pend = None
                continue
            if l <= pend["entry"]:                                  # 지정가 체결
                state, fill_i = "trade", i
                ob["used"] = True
                if l <= pend["sl"]:                                 # 같은 봉에서 손절까지 → 손절 처리
                    state = "exit"
                else:
                    i += 1
                    continue
            else:
                i += 1
                continue

        if state in ("trade", "exit"):
            e, sl, tp, dist = pend["entry"], pend["sl"], pend["tp"], pend["dist"]
            mag = abs(e)
            res = None
            if state == "exit" or l <= sl:
                px = sl - cfg["slip"] * mag
                res = (px - e) / dist - (cfg["maker"] + cfg["taker"]) * mag / dist
            elif h >= tp:
                res = (tp - e) / dist - 2 * cfg["maker"] * mag / dist
            elif i - fill_i >= cfg["hold_bars"]:
                px = c - cfg["slip"] * mag
                res = (px - e) / dist - (cfg["maker"] + cfg["taker"]) * mag / dist
            if res is not None:
                trades.append({"t": m5[fill_i][0], "side": "short" if neg else "long",
                               "r": res, "rr": pend["rr"]})
                state, pend = "idle", None
            i += 1
    return trades


def simulate(kl1h, kl5m, cfg=CFG):
    tr = run_side(kl1h, kl5m, cfg, False) + run_side(kl1h, kl5m, cfg, True)
    tr.sort(key=lambda x: x["t"])
    return tr


def stats(ts, name):
    if not ts:
        return f"{name}: 거래 없음"
    wins = [t["r"] for t in ts if t["r"] > 0]
    loss = [t["r"] for t in ts if t["r"] <= 0]
    tot = sum(t["r"] for t in ts)
    pf = (sum(wins) / -sum(loss)) if loss and sum(loss) < 0 else float("inf")
    eq = peak = mdd = 0.0
    for t in ts:
        eq += t["r"]; peak = max(peak, eq); mdd = max(mdd, peak - eq)
    rr = sum(t["rr"] for t in ts) / len(ts)
    return (f"{name}: {len(ts)}회 · 승률 {len(wins) / len(ts) * 100:.0f}% · 평균손익비 1:{rr:.1f}\n"
            f"   평균 {tot / len(ts):+.2f}R · 합계 {tot:+.1f}R · PF {pf:.2f} · 최대낙폭 {mdd:.1f}R")


def main():
    ap = argparse.ArgumentParser(description="OB+BOS 백테스트")
    ap.add_argument("--top", type=int, default=30)
    ap.add_argument("--days", type=int, default=75)
    args = ap.parse_args()

    at.load_env()
    cfg = ba.load_config()
    cfg.update(at.TRADE_DEFAULTS)
    if os.path.exists(at.TRADE_CONFIG_PATH):
        with open(at.TRADE_CONFIG_PATH, encoding="utf-8") as f:
            cfg.update(json.load(f))
    if not cfg.get("telegram_chat_id"):
        cfg["telegram_chat_id"] = (at.load_state().get("chat_id")
                                   or ba.tg_find_chat_id(cfg["telegram_bot_token"]) or "")
    syms, _ = ba.get_universe(cfg)
    syms = syms[:args.top]
    ba.tg_send(cfg, f"🧪 OB+BOS 백테스트 시작: 상위 {len(syms)}개 종목 · 최근 {args.days}일\n"
                    f"5분봉 데이터가 많아서 10~20분 걸려요…")
    allt, per, fixed = [], [], []
    cfg2 = dict(CFG, fixed_rr=2.0)
    t0 = time.time()
    for k, sym in enumerate(syms):
        try:
            kl1 = at.fetch_hist(sym, "1h", args.days * 24 + 200)
            kl5 = at.fetch_hist(sym, "5m", args.days * 288)
            tr = simulate(kl1, kl5)
            allt += tr
            fixed += simulate(kl1, kl5, cfg2)
            s = sum(t["r"] for t in tr)
            per.append((sym, len(tr), s))
            ba.log(f"[{k + 1}/{len(syms)}] {sym}: {len(tr)}회 {s:+.1f}R")
        except Exception as e:
            ba.log(f"{sym} 실패: {e}")
    allt.sort(key=lambda t: t["t"])

    risk = 1.0
    tot = sum(t["r"] for t in allt)
    avg = tot / len(allt) if allt else 0
    verdict = ("✅ 플러스 — 소액(위험 1%)으로 실전 시험 가능" if avg > 0.1 else
               "⚠️ 거의 본전 — 수수료·미끄러짐에 지기 쉬움" if avg > -0.05 else
               "❌ 마이너스 — 이 규칙으로 실전 매매 비추천")
    per.sort(key=lambda x: -x[2])
    best = ", ".join(f"{s.replace('USDT', '')} {r:+.1f}R" for s, _, r in per[:3])
    worst = ", ".join(f"{s.replace('USDT', '')} {r:+.1f}R" for s, _, r in per[-3:])
    msg = ("🧪 OB+BOS 백테스트 결과 (수수료·미끄러짐 포함)\n"
           f"최근 {args.days}일 · 상위 {len(syms)}개 종목 · {(time.time() - t0) / 60:.0f}분 소요\n\n"
           + "\n".join([stats(allt, "전체"),
                        stats([t for t in allt if t["side"] == "long"], "🟢 롱"),
                        stats([t for t in allt if t["side"] == "short"], "🔴 숏")])
           + "\n\n[비교] 익절을 1:2로 고정했다면\n" + stats(fixed, "전체")
           + f"\n\n잘 된 종목: {best}\n안 된 종목: {worst}\n"
           f"\n월 평균 거래 {len(allt) / args.days * 30:.0f}회\n"
           f"위험 1%로 했다면 합계 {tot:+.1f}R ≈ 잔고 {tot * risk:+.0f}% (포지션 겹침 무시)\n"
           f"판정: {verdict}")
    print(msg)
    ba.tg_send(cfg, msg)


if __name__ == "__main__":
    main()
