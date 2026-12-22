#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
바이낸스 USDⓈ-M 선물 추세추종 앙상블 봇 (주 1회 리밸런싱)

규칙
- 거래대금(최근 30일 평균) 상위 30개 코인 (주식·원자재·스테이블코인 제외, 상장 92일 이상)
- 각 코인: 현재가를 20·40·60·90일 전 종가와 비교 → 오르면 +1, 내리면 -1 → 평균 = 신호(-1 ~ +1)
- 비중 = 신호 × 목표변동성 / 코인의 연변동성(30일) / 30, 전체 레버리지(총 노출) 최대 2배
- 7일마다 비중대로 맞춤 (손절·익절 주문 없음. 백테스트와 같은 방식)

2020-01 ~ 2026-12 백테스트 (상장폐지 포함, 수수료·펀딩비 포함, 136 USDT 최소주문 반영, 목표변동성 1.0):
연평균 약 +19%, 최대낙폭 약 -33%.  ※ 과거 결과이며 미래를 보장하지 않습니다. 원금 손실 가능.

텔레그램: /상태 /정지 /재개 /전체청산 /리밸런싱
"""
import argparse
import json
import math
import os
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone

import binance_alert as ba
from autotrade import (BinanceError, Futures, TRADFI_BASES, dec_floor, load_env)

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_PATH = os.path.join(HERE, "trend_state.json")
CONFIG_PATH = os.path.join(HERE, "trend_config.json")      # 있으면 아래 값을 덮어씀
DAY = 86400

CFG = {
    "top": 30,                     # 거래대금 상위 몇 개 코인
    "lookbacks": [20, 40, 60, 90],  # 추세 판단 기간(일)
    "target_vol": 1.0,             # 공격적 = 1.0 / 보수적 = 0.5
    "gross_max": 2.0,              # 총 노출 최대 (잔고의 2배)
    "rebalance_days": 7,           # 리밸런싱 주기
    "min_history_days": 92,        # 상장 후 최소 일수
    "leverage": 5,                 # 거래소 레버리지 설정값 (실제 노출은 gross_max로 제한)
    "min_order_usdt": 5.5,         # 이보다 작은 포지션은 잡지 않음 (바이낸스 최소 주문)
    "min_adjust_usdt": 6.0,        # 이보다 작은 비중 조정은 생략 (수수료 절약)
    "prefilter": 80,               # 24시간 거래대금 상위 몇 개에서 30일 평균을 계산할지
}


def log(msg):
    ba.log(msg)


def load_state():
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"paused": False, "tg_offset": 0, "last_rebalance": 0, "orders_cleaned": False}


def save_state(st):
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE_PATH)


# ───────────────────────── 신호 계산 (백테스트와 동일) ─────────────────────────
def ann_vol(closes, n=30):
    r = [closes[j] / closes[j - 1] - 1 for j in range(len(closes) - n, len(closes))]
    m = sum(r) / n
    return (sum((x - m) ** 2 for x in r) / n) ** 0.5 * math.sqrt(365)


def signal(closes, lookbacks):
    c = closes[-1]
    return sum(1 if c > closes[-1 - L] else -1 for L in lookbacks) / len(lookbacks)


def target_weights(daily, cfg):
    """daily: {sym: [closes...]} (마감된 일봉, 오래된 것 → 최신), 이미 상위 N개로 골라진 상태."""
    n = len(daily)
    w = {}
    for s, closes in daily.items():
        if len(closes) < max(cfg["lookbacks"]) + 2:
            continue
        sig = signal(closes, cfg["lookbacks"])
        if sig == 0:
            continue
        v = ann_vol(closes)
        if v <= 0:
            continue
        w[s] = sig * cfg["target_vol"] / v / n
    g = sum(abs(x) for x in w.values())
    if g > cfg["gross_max"]:
        w = {k: x * cfg["gross_max"] / g for k, x in w.items()}
    return w


def closed_daily(sym, limit=130):
    kl = ba.fapi_get("/fapi/v1/klines", {"symbol": sym, "interval": "1d", "limit": limit})
    now = int(time.time() * 1000)
    return [k for k in kl if int(k[6]) < now]


def pick_universe(filters, cfg):
    """24h 거래대금으로 먼저 추리고, 최근 30일 평균 거래대금 상위 N개 + 그 일봉."""
    tick = {t["symbol"]: float(t["quoteVolume"]) for t in ba.fapi_get("/fapi/v1/ticker/24hr")}
    ok = [s for s, f in filters.items()
          if s.endswith("USDT") and f.get("utype", "COIN") == "COIN"
          and f.get("base") not in TRADFI_BASES and f.get("base") not in ba.STABLES]
    ok.sort(key=lambda s: -tick.get(s, 0))
    rows = []
    for s in ok[:cfg["prefilter"]]:
        try:
            kl = closed_daily(s)
        except Exception as e:
            log(f"{s} 일봉 실패: {e}")
            continue
        if len(kl) < cfg["min_history_days"]:
            continue
        vol30 = sum(float(k[7]) for k in kl[-30:]) / 30
        rows.append((vol30, s, [float(k[4]) for k in kl]))
        time.sleep(0.05)
    rows.sort(reverse=True)
    return {s: closes for _, s, closes in rows[:cfg["top"]]}


# ───────────────────────── 봇 ─────────────────────────
class TrendBot:
    def __init__(self):
        load_env()
        self.cfg = dict(CFG)
        if os.path.exists(CONFIG_PATH):
            with open(CONFIG_PATH, encoding="utf-8") as f:
                self.cfg.update(json.load(f))
        self.tg = ba.load_config()
        key, sec = os.environ.get("BINANCE_API_KEY", ""), os.environ.get("BINANCE_API_SECRET", "")
        if not key or not sec:
            sys.exit(".env 파일에 BINANCE_API_KEY / BINANCE_API_SECRET 이 없습니다.")
        self.fx = Futures(key, sec)
        self.st = load_state()
        if not self.tg["telegram_chat_id"] and self.st.get("chat_id"):
            self.tg["telegram_chat_id"] = self.st["chat_id"]

    def say(self, text):
        log(text.replace("\n", " | "))
        ba.tg_send(self.tg, text)

    def check(self):
        self.fx.sync_time()
        try:
            wallet, avail, upnl = self.fx.balance()
        except BinanceError as e:
            self.say(f"❌ 바이낸스 연결 실패\n{e}")
            sys.exit(1)
        if self.fx.hedge_mode():
            self.say("❌ 선물 '양방향(Hedge) 모드'가 켜져 있습니다. 단방향(One-way)으로 바꿔주세요.")
            sys.exit(1)
        self.fx.load_filters()
        return wallet + upnl

    # ── 주문 ──
    def set_cross(self, sym):
        try:
            self.fx.req("POST", "/fapi/v1/marginType", {"symbol": sym, "marginType": "CROSSED"}, signed=True)
        except BinanceError:
            pass   # 이미 교차이거나, 포지션이 있어 못 바꾸는 경우 (그대로 진행)
        try:
            self.fx.req("POST", "/fapi/v1/leverage", {"symbol": sym, "leverage": self.cfg["leverage"]}, signed=True)
        except BinanceError as e:
            log(f"{sym} 레버리지 설정 실패: {e}")

    def plan(self, equity):
        uni = pick_universe(self.fx.filters, self.cfg)
        w = target_weights(uni, self.cfg)
        pos = self.fx.positions()
        prices = {s: c[-1] for s, c in uni.items()}
        orders = []
        for s in set(w) | set(pos):
            f = self.fx.filters.get(s)
            if not f:
                continue
            cur_amt = pos.get(s, {}).get("amt", 0.0)
            px = pos[s]["mark"] if s in pos and pos[s].get("mark") else prices.get(s)
            if not px:
                continue
            want_usdt = w.get(s, 0.0) * equity
            if abs(want_usdt) < self.cfg["min_order_usdt"]:
                want_usdt = 0.0
            want_amt = want_usdt / px
            diff = want_amt - cur_amt
            if want_usdt == 0.0 and cur_amt != 0:
                orders.append({"sym": s, "side": "SELL" if cur_amt > 0 else "BUY",
                               "qty": dec_floor(abs(cur_amt), f["step"]), "reduce": True, "usdt": -abs(cur_amt) * px})
                continue
            if abs(diff) * px < self.cfg["min_adjust_usdt"]:
                continue
            reduce = cur_amt != 0 and (diff > 0) != (cur_amt > 0) and abs(diff) <= abs(cur_amt)
            qty = dec_floor(min(abs(diff), f["max_qty"]), f["step"])
            if float(qty) < f["min_qty"] or (not reduce and float(qty) * px < f["min_notional"]):
                continue
            orders.append({"sym": s, "side": "BUY" if diff > 0 else "SELL", "qty": qty, "reduce": reduce,
                           "usdt": diff * px})
        orders.sort(key=lambda o: not o["reduce"])         # 줄이는 주문 먼저 (증거금 확보)
        return w, pos, orders

    def rebalance(self, reason="정기"):
        equity = self.check()
        if not self.st.get("orders_cleaned"):
            # 이전 봇이 걸어 둔 손절·익절 주문 정리 (이 봇은 조건부 주문을 쓰지 않음)
            for s in self.fx.positions():
                self.fx.cancel_all_algo(s)
            self.st["orders_cleaned"] = True
            save_state(self.st)
        w, pos, orders = self.plan(equity)
        done, fails = [], []
        for o in orders:
            try:
                if not o["reduce"]:
                    self.set_cross(o["sym"])
                self.fx.market(o["sym"], o["side"], o["qty"], reduce=o["reduce"])
                done.append(o)
                if o["reduce"] and o["sym"] not in w:
                    self.fx.cancel_all_algo(o["sym"])
            except Exception as e:
                fails.append(f"{o['sym']}: {e}")
            time.sleep(0.2)
        self.st["last_rebalance"] = time.time()
        save_state(self.st)
        longs = sorted(((x, s) for s, x in w.items() if x * equity >= self.cfg["min_order_usdt"]), reverse=True)
        shorts = sorted((x, s) for s, x in w.items() if -x * equity >= self.cfg["min_order_usdt"])
        gross = sum(abs(x) for x in w.values() if abs(x) * equity >= self.cfg["min_order_usdt"])
        fmt = lambda xs: ", ".join(f"{s.replace('USDT', '')} {abs(x) * equity:,.0f}" for x, s in xs[:8]) or "없음"
        self.say(f"🔄 {reason} 리밸런싱 완료 · 잔고 {equity:,.2f} USDT · 총 노출 {gross:.2f}배\n"
                 f"🟢 롱 {len(longs)}개: {fmt(longs)}\n🔴 숏 {len(shorts)}개: {fmt(shorts)}\n"
                 f"주문 {len(done)}건" + (f" · 실패 {len(fails)}건\n" + "\n".join(fails[:5]) if fails else "")
                 + f"\n다음 리밸런싱: {self.next_time():%m/%d %H:%M} (한국시간)")

    def next_time(self):
        last = self.st.get("last_rebalance", 0)
        t = (int(last // DAY) + self.cfg["rebalance_days"]) * DAY + 300 if last else time.time()
        return datetime.fromtimestamp(t, timezone(timedelta(hours=9)))

    def due(self):
        """첫 실행은 바로, 그 뒤로는 7일 뒤 UTC 0시 5분(한국시간 오전 9시 5분, 일봉 마감 직후)."""
        last = self.st.get("last_rebalance", 0)
        if not last:
            return True
        now = time.time()
        return int(now // DAY) - int(last // DAY) >= self.cfg["rebalance_days"] and now % DAY >= 300

    def close_all(self):
        pos = self.fx.positions()
        for s, p in pos.items():
            self.fx.cancel_all_algo(s)
            f = self.fx.filters.get(s, {"step": "0.001"})
            self.fx.market(s, "SELL" if p["amt"] > 0 else "BUY", dec_floor(abs(p["amt"]), f["step"]), reduce=True)
        self.say(f"🧹 전체 청산 완료 ({len(pos)}개)")

    def status_text(self):
        wallet, avail, upnl = self.fx.balance()
        pos = self.fx.positions()
        gross = sum(abs(p["amt"]) * p["mark"] for p in pos.values())
        eq = wallet + upnl
        lines = [f"💰 잔고 {eq:,.2f} USDT (미실현 {upnl:+,.2f}) · 총 노출 {gross / eq if eq else 0:.2f}배",
                 "상태: " + ("⏸ 정지" if self.st.get("paused") else "▶ 추세추종 매매 중"),
                 f"다음 리밸런싱: {self.next_time():%m/%d %H:%M}"]
        for s, p in sorted(pos.items(), key=lambda x: -abs(x[1]["amt"] * x[1]["mark"])):
            lines.append(f"{'롱' if p['amt'] > 0 else '숏'} {s.replace('USDT', '')} {abs(p['amt']) * p['mark']:,.1f} USDT  {p['upnl']:+,.2f}")
        return "\n".join(lines)

    def poll_commands(self):
        token, chat = self.tg["telegram_bot_token"], str(self.tg["telegram_chat_id"])
        if not token or not chat:
            return
        try:
            url = f"https://api.telegram.org/bot{token}/getUpdates?timeout=0&offset={self.st.get('tg_offset', 0)}"
            with urllib.request.urlopen(url, timeout=15) as r:
                ups = json.loads(r.read().decode()).get("result", [])
        except Exception:
            return
        for u in ups:
            self.st["tg_offset"] = u["update_id"] + 1
            m = u.get("message") or {}
            if str((m.get("chat") or {}).get("id")) != chat:
                continue
            t = (m.get("text") or "").strip().lower()
            try:
                if t in ("/status", "/상태", "상태"):
                    self.say(self.status_text())
                elif t in ("/pause", "/정지", "정지"):
                    self.st["paused"] = True
                    self.say("⏸ 리밸런싱을 멈췄어요. 지금 포지션은 그대로 둡니다.\n전부 정리: /전체청산 · 다시 시작: /재개")
                elif t in ("/resume", "/재개", "재개"):
                    self.st["paused"] = False
                    self.say("▶ 다시 시작했어요.")
                elif t in ("/closeall", "/전체청산", "전체청산"):
                    self.st["paused"] = True
                    self.close_all()
                    self.say("⏸ 청산 후 멈췄어요. 다시 시작: /재개")
                elif t in ("/rebalance", "/리밸런싱", "리밸런싱"):
                    self.rebalance("수동")
                elif t in ("/help", "/start", "/도움말"):
                    self.say("명령어\n/상태 · /정지 · /재개 · /전체청산 · /리밸런싱")
            except Exception as e:
                self.say(f"⚠️ 명령 처리 실패: {e}")
        save_state(self.st)

    def run(self):
        eq = self.check()
        self.say(f"🤖 추세추종 봇 시작 · 잔고 {eq:,.2f} USDT\n"
                 f"거래대금 상위 {self.cfg['top']}개 · 20/40/60/90일 추세 · {self.cfg['rebalance_days']}일마다 리밸런싱\n"
                 f"목표변동성 {self.cfg['target_vol']:g} (공격적) · 총 노출 최대 {self.cfg['gross_max']:g}배\n"
                 "명령어: /상태 /정지 /재개 /전체청산 /리밸런싱")
        while True:
            try:
                self.poll_commands()
                if not self.st.get("paused") and self.due():
                    self.rebalance("첫" if not self.st.get("last_rebalance") else "정기")
            except Exception as e:
                log(f"오류: {e}")
                if time.time() - self.st.get("last_err", 0) > 1800:
                    self.st["last_err"] = time.time()
                    self.say(f"⚠️ 오류가 났지만 계속 실행 중이에요\n{e}")
                time.sleep(60)
            time.sleep(10)


def main():
    ap = argparse.ArgumentParser(description="추세추종 앙상블 봇")
    ap.add_argument("--check", action="store_true", help="연결 점검 + 지금 리밸런싱하면 낼 주문 미리보기 (주문 안 함)")
    ap.add_argument("--status", action="store_true")
    a = ap.parse_args()
    b = TrendBot()
    if a.check:
        eq = b.check()
        w, pos, orders = b.plan(eq)
        print(f"잔고 {eq:,.2f} USDT · 목표 코인 {len([x for x in w.values() if abs(x) * eq >= b.cfg['min_order_usdt']])}개")
        for o in orders:
            print(f"  {o['side']:4s} {o['sym']:14s} {o['qty']:>14s}  ({o['usdt']:+,.1f} USDT){'  [줄이기]' if o['reduce'] else ''}")
        b.say(f"✅ 추세추종 봇 점검 OK · 잔고 {eq:,.2f} USDT · 첫 리밸런싱 주문 {len(orders)}건 예정")
        return
    if a.status:
        b.check()
        print(b.status_text())
        return
    b.run()


if __name__ == "__main__":
    main()
