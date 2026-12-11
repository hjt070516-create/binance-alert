#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
바이낸스 USDⓈ-M 선물 자동매매 (binance_alert.py 신호 사용)

- 롱 신호 → 시장가 롱, 숏 신호 → 시장가 숏
- 진입 직후 손절(STOP_MARKET) / 1차 익절(절반) / 2차 익절 주문을 바이낸스에 걸어둠
- 1차 익절이 체결되면 손절가를 진입가(본전)로 이동
- 1회 손실 = 잔고의 risk_per_trade_pct %, 동시 포지션 수 제한, 하루 손실 한도 도달 시 그날 신규 진입 중단
- 텔레그램 명령: /상태 /정지 /재개 /전체청산  (영문 /status /pause /resume /closeall)

미국 등 제한 지역 서버에서는 주문이 거부됩니다. 서울 등 허용 지역 서버에서 실행하세요.
※ 투자 조언이 아닙니다. 자동매매는 원금 전부를 잃을 수 있습니다.
"""
import argparse
import hashlib
import hmac
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP

import binance_alert as ba

HERE = os.path.dirname(os.path.abspath(__file__))
ENV_PATH = os.path.join(HERE, ".env")
STATE_PATH = os.path.join(HERE, "trade_state.json")
KST = timezone(timedelta(hours=9))

TRADE_DEFAULTS = {
    "risk_per_trade_pct": 2.0,        # 손절 1번에 잃는 돈 = 잔고의 2%
    "max_positions": 3,               # 동시에 들고 있을 최대 포지션 수
    "daily_loss_limit_pct": 6.0,      # 하루 잔고가 6% 줄면 그날은 신규 진입 중단
    "max_margin_per_trade_pct": 20.0, # 한 포지션 증거금은 사용 가능 잔고의 20%까지
    "move_stop_to_breakeven": True,   # 1차 익절 후 손절을 본전으로
}


# ───────────────────────── 공통 ─────────────────────────
def load_env():
    if os.path.exists(ENV_PATH):
        with open(ENV_PATH, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip())


def load_state():
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"open": {}, "paused": False, "tg_offset": 0}


def save_state(st):
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE_PATH)


def dec_floor(x, step):
    s = Decimal(str(step))
    q = (Decimal(str(x)) / s).to_integral_value(ROUND_DOWN) * s
    return format(q.normalize(), "f")


def dec_round(x, step):
    s = Decimal(str(step))
    q = (Decimal(str(x)) / s).to_integral_value(ROUND_HALF_UP) * s
    return format(q.normalize(), "f")


class BinanceError(Exception):
    def __init__(self, status, body):
        self.status, self.body = status, body
        try:
            self.code = json.loads(body).get("code")
        except Exception:
            self.code = None
        super().__init__(f"HTTP {status}: {body}")


# ───────────────────────── 바이낸스 선물 API ─────────────────────────
class Futures:
    BASE = "https://fapi.binance.com"

    def __init__(self, key, secret):
        self.key, self.secret = key, secret.encode()
        self.offset = 0
        self.filters = {}

    def req(self, method, path, params=None, signed=False):
        params = {k: v for k, v in (params or {}).items() if v is not None}
        if signed:
            params["timestamp"] = int(time.time() * 1000) + self.offset
            params["recvWindow"] = 10000
        qs = urllib.parse.urlencode(params)
        if signed:
            qs += "&signature=" + hmac.new(self.secret, qs.encode(), hashlib.sha256).hexdigest()
        url = self.BASE + path + ("?" + qs if qs else "")
        r = urllib.request.Request(url, method=method, headers={"X-MBX-APIKEY": self.key})
        try:
            with urllib.request.urlopen(r, timeout=20) as resp:
                return json.loads(resp.read().decode() or "{}")
        except urllib.error.HTTPError as e:
            raise BinanceError(e.code, e.read().decode())

    def sync_time(self):
        srv = self.req("GET", "/fapi/v1/time")["serverTime"]
        self.offset = srv - int(time.time() * 1000)

    def load_filters(self):
        info = self.req("GET", "/fapi/v1/exchangeInfo")
        out = {}
        for s in info["symbols"]:
            if s.get("contractType") != "PERPETUAL" or s.get("status") != "TRADING":
                continue
            f = {x["filterType"]: x for x in s["filters"]}
            lot = f.get("MARKET_LOT_SIZE") or f.get("LOT_SIZE")
            out[s["symbol"]] = {
                "step": lot["stepSize"], "min_qty": float(lot["minQty"]),
                "max_qty": float(lot.get("maxQty", 1e18)),
                "tick": f["PRICE_FILTER"]["tickSize"],
                "min_notional": float((f.get("MIN_NOTIONAL") or {}).get("notional", 5)),
            }
        self.filters = out
        return out

    def balance(self):
        for path in ("/fapi/v3/balance", "/fapi/v2/balance"):
            try:
                for b in self.req("GET", path, signed=True):
                    if b["asset"] == "USDT":
                        return float(b["balance"]), float(b["availableBalance"]), float(b.get("crossUnPnl", 0))
                return 0.0, 0.0, 0.0
            except BinanceError as e:
                if e.status != 404:
                    raise
        raise RuntimeError("잔고 조회 실패")

    def positions(self):
        for path in ("/fapi/v3/positionRisk", "/fapi/v2/positionRisk"):
            try:
                out = {}
                for p in self.req("GET", path, signed=True):
                    amt = float(p["positionAmt"])
                    if amt != 0:
                        out[p["symbol"]] = {"amt": amt, "entry": float(p["entryPrice"]),
                                            "upnl": float(p.get("unRealizedProfit", 0)),
                                            "mark": float(p.get("markPrice", 0))}
                return out
            except BinanceError as e:
                if e.status != 404:
                    raise
        raise RuntimeError("포지션 조회 실패")

    def hedge_mode(self):
        return self.req("GET", "/fapi/v1/positionSide/dual", signed=True).get("dualSidePosition", False)

    def max_leverage(self, symbol):
        try:
            br = self.req("GET", "/fapi/v1/leverageBracket", {"symbol": symbol}, signed=True)
            if isinstance(br, list):
                br = br[0]
            return int(br["brackets"][0]["initialLeverage"])
        except Exception:
            return 20

    def prepare(self, symbol, leverage):
        try:
            self.req("POST", "/fapi/v1/marginType", {"symbol": symbol, "marginType": "ISOLATED"}, signed=True)
        except BinanceError as e:
            if e.code != -4046:  # 이미 격리 모드
                raise
        self.req("POST", "/fapi/v1/leverage", {"symbol": symbol, "leverage": leverage}, signed=True)

    def market(self, symbol, side, qty, reduce=False):
        return self.req("POST", "/fapi/v1/order", {
            "symbol": symbol, "side": side, "type": "MARKET", "quantity": qty,
            "reduceOnly": "true" if reduce else None, "newOrderRespType": "RESULT"}, signed=True)

    def algo(self, symbol, side, otype, trigger, qty=None, close=False):
        return self.req("POST", "/fapi/v1/algoOrder", {
            "algoType": "CONDITIONAL", "symbol": symbol, "side": side, "type": otype,
            "triggerPrice": trigger, "workingType": "MARK_PRICE", "priceProtect": "true",
            "closePosition": "true" if close else None,
            "quantity": None if close else qty, "reduceOnly": None if close else "true"}, signed=True)

    def cancel_algo(self, algo_id):
        return self.req("DELETE", "/fapi/v1/algoOrder", {"algoId": algo_id}, signed=True)

    def cancel_all_algo(self, symbol):
        try:
            self.req("DELETE", "/fapi/v1/algoOpenOrders", {"symbol": symbol}, signed=True)
        except BinanceError:
            pass
        try:
            self.req("DELETE", "/fapi/v1/allOpenOrders", {"symbol": symbol}, signed=True)
        except BinanceError:
            pass

    def realized(self, symbol, since_ms):
        try:
            rows = self.req("GET", "/fapi/v1/income", {"symbol": symbol, "startTime": since_ms, "limit": 1000}, signed=True)
            return sum(float(r["income"]) for r in rows
                       if r["incomeType"] in ("REALIZED_PNL", "COMMISSION", "FUNDING_FEE"))
        except Exception:
            return None


# ───────────────────────── 트레이더 ─────────────────────────
class Trader:
    def __init__(self):
        load_env()
        self.cfg = dict(TRADE_DEFAULTS)
        self.cfg.update(ba.load_config())
        key, sec = os.environ.get("BINANCE_API_KEY", ""), os.environ.get("BINANCE_API_SECRET", "")
        if not key or not sec:
            sys.exit(".env 파일에 BINANCE_API_KEY / BINANCE_API_SECRET 이 없습니다. setup_server.sh 를 실행하세요.")
        self.fx = Futures(key, sec)
        self.st = load_state()
        if not self.cfg["telegram_chat_id"]:
            cid = self.st.get("chat_id") or ba.tg_find_chat_id(self.cfg["telegram_bot_token"])
            if cid:
                self.cfg["telegram_chat_id"] = self.st["chat_id"] = cid

    def say(self, text):
        ba.log(text.replace("\n", " | "))
        ba.tg_send(self.cfg, text)

    # ── 점검 ──
    def check(self):
        self.fx.sync_time()
        try:
            wallet, avail, _ = self.fx.balance()
        except BinanceError as e:
            msg = {-2015: "API 키가 틀렸거나, 선물 권한이 꺼져 있거나, 이 서버 IP가 허용 목록에 없습니다.",
                   -2014: "API 키 형식이 잘못되었습니다.", -1022: "Secret 키가 틀렸습니다."}.get(e.code, str(e))
            if e.status == 451:
                msg = "이 서버 지역에서는 바이낸스 거래가 막혀 있습니다. 서울 등 다른 지역 서버를 쓰세요."
            self.say(f"❌ 바이낸스 연결 실패\n{msg}")
            sys.exit(1)
        if self.fx.hedge_mode():
            self.say("❌ 선물 '양방향(Hedge) 모드'가 켜져 있습니다.\n바이낸스 선물 화면 → 설정 → 포지션 모드 → '단방향(One-way)'으로 바꿔주세요.")
            sys.exit(1)
        self.fx.load_filters()
        return wallet, avail

    # ── 하루 손실 한도 ──
    def daily_guard(self, wallet):
        today = datetime.now(KST).strftime("%Y-%m-%d")
        if self.st.get("day") != today:
            self.st.update(day=today, day_start=wallet, halted=False)
        start = self.st.get("day_start") or wallet
        if not self.st.get("halted") and wallet < start * (1 - self.cfg["daily_loss_limit_pct"] / 100):
            self.st["halted"] = True
            self.say(f"🛑 오늘 손실 한도 도달 ({(wallet / start - 1) * 100:.1f}%)\n내일(한국시간 0시)까지 신규 진입을 멈춥니다. 보유 포지션은 그대로 관리돼요.")
        return not self.st.get("halted")

    # ── 진입 ──
    def open(self, sym, side, r, wallet, avail):
        f = self.fx.filters[sym]
        d = 1 if side == "buy" else -1
        a, p = r["atr"], r["price"]
        sm, tm = self.cfg["atr_stop_mult"], self.cfg["atr_target_mult"]
        stop_pct = sm * a / p
        if stop_pct <= 0:
            return
        lev = max(1, min(self.cfg["max_leverage"], int(self.cfg["max_loss_pct"] / (stop_pct * 100)),
                         self.fx.max_leverage(sym)))
        notional = wallet * self.cfg["risk_per_trade_pct"] / 100 / stop_pct
        notional = min(notional, avail * self.cfg["max_margin_per_trade_pct"] / 100 * lev)
        qty = dec_floor(min(notional / p, f["max_qty"]), f["step"])
        if float(qty) < f["min_qty"] or float(qty) * p < f["min_notional"]:
            ba.log(f"{sym} 잔고 부족으로 건너뜀 (필요 최소 {f['min_notional']} USDT)")
            return

        self.fx.prepare(sym, lev)
        o_side, c_side = ("BUY", "SELL") if d == 1 else ("SELL", "BUY")
        res = self.fx.market(sym, o_side, qty)
        entry = float(res.get("avgPrice") or 0) or p
        filled = res.get("executedQty") or qty
        sl = dec_round(entry - d * sm * a, f["tick"])
        tp1 = dec_round(entry + d * tm * a / 2, f["tick"])
        tp2 = dec_round(entry + d * tm * a, f["tick"])

        # 손절 주문이 안 걸리면 즉시 청산 (손절 없는 포지션은 절대 두지 않음)
        try:
            sl_res = self.fx.algo(sym, c_side, "STOP_MARKET", sl, close=True)
        except Exception as e:
            self.fx.market(sym, c_side, filled, reduce=True)
            self.say(f"⚠️ {sym} 손절 주문 실패로 바로 청산했어요.\n{e}")
            return
        half = dec_floor(float(filled) / 2, f["step"])
        tp1_ok = True
        try:
            if float(half) >= f["min_qty"] and float(half) * entry >= f["min_notional"]:
                self.fx.algo(sym, c_side, "TAKE_PROFIT_MARKET", tp1, qty=half)
            else:
                tp1_ok = False
            self.fx.algo(sym, c_side, "TAKE_PROFIT_MARKET", tp2, close=True)
        except Exception as e:
            self.say(f"⚠️ {sym} 익절 주문 일부 실패 (손절은 걸려 있어요)\n{e}")

        self.st["open"][sym] = {"side": side, "qty": float(filled), "entry": entry, "sl_algo": sl_res.get("algoId"),
                                "be_done": not tp1_ok, "since": int(time.time() * 1000), "tick": f["tick"]}
        save_state(self.st)
        label = "🟢 롱 진입" if d == 1 else "🔴 숏 진입"
        reasons = r["buy"] if d == 1 else r["sell"]
        margin = float(filled) * entry / lev
        self.say(f"{label}  {sym}  {lev}배\n"
                 + "\n".join(f"• {x}" for x in reasons)
                 + f"\n\n진입가   {entry:g}\n수량     {filled} (약 {float(filled) * entry:,.1f} USDT, 증거금 {margin:,.1f})"
                 f"\n손절가   {sl}  (손실 약 {wallet * self.cfg['risk_per_trade_pct'] / 100:,.1f} USDT)"
                 f"\n1차 익절 {tp1}" + (" (절반)" if tp1_ok else "") + f"\n2차 익절 {tp2}")

    # ── 보유 포지션 관리 ──
    def manage(self, pos):
        for sym, info in list(self.st["open"].items()):
            p = pos.get(sym)
            if not p:  # 청산됨
                self.fx.cancel_all_algo(sym)
                pnl = self.fx.realized(sym, info["since"])
                emoji = "✅" if (pnl or 0) > 0 else "❌"
                self.say(f"{emoji} {sym} 포지션 종료" + (f"\n손익 {pnl:+,.2f} USDT (수수료 포함)" if pnl is not None else ""))
                del self.st["open"][sym]
                continue
            # 1차 익절 체결 → 손절을 본전으로
            if (self.cfg["move_stop_to_breakeven"] and not info["be_done"]
                    and abs(p["amt"]) < info["qty"] * 0.95):
                c_side = "SELL" if info["side"] == "buy" else "BUY"
                be = dec_round(info["entry"], info["tick"])
                try:
                    new = self.fx.algo(sym, c_side, "STOP_MARKET", be, close=True)
                    if info.get("sl_algo"):
                        try:
                            self.fx.cancel_algo(info["sl_algo"])
                        except Exception:
                            pass
                    info.update(sl_algo=new.get("algoId"), be_done=True)
                    self.say(f"🔒 {sym} 1차 익절 완료 → 손절가를 본전({be})으로 옮겼어요")
                except Exception as e:
                    ba.log(f"{sym} 본전 이동 실패: {e}")
        # 수동으로 연 포지션 등 봇이 모르는 포지션은 건드리지 않음
        save_state(self.st)

    def close_all(self):
        pos = self.fx.positions()
        for sym, p in pos.items():
            self.fx.cancel_all_algo(sym)
            f = self.fx.filters.get(sym, {"step": "0.001"})
            self.fx.market(sym, "SELL" if p["amt"] > 0 else "BUY", dec_floor(abs(p["amt"]), f["step"]), reduce=True)
        for sym in list(self.st["open"]):
            self.fx.cancel_all_algo(sym)
        self.st["open"] = {}
        save_state(self.st)
        self.say(f"🧹 전체 청산 완료 ({len(pos)}개 포지션)")

    def status_text(self):
        wallet, avail, upnl = self.fx.balance()
        pos = self.fx.positions()
        lines = [f"💰 잔고 {wallet:,.2f} USDT (사용 가능 {avail:,.2f})",
                 f"미실현 손익 {upnl:+,.2f}",
                 "상태: " + ("⏸ 정지" if self.st.get("paused") else "🛑 오늘 한도 도달" if self.st.get("halted") else "▶ 자동매매 중")]
        for s, p in pos.items():
            lines.append(f"{'롱' if p['amt'] > 0 else '숏'} {s}  진입 {p['entry']:g} → {p['mark']:g}  {p['upnl']:+,.2f}")
        if not pos:
            lines.append("보유 포지션 없음")
        return "\n".join(lines)

    # ── 텔레그램 명령 ──
    def poll_commands(self):
        token, chat = self.cfg["telegram_bot_token"], str(self.cfg["telegram_chat_id"])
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
                    self.say("⏸ 신규 진입을 멈췄어요. 보유 포지션의 손절·익절은 그대로 유지돼요.\n다시 시작: /재개")
                elif t in ("/resume", "/재개", "재개"):
                    self.st["paused"] = False
                    self.say("▶ 자동매매를 다시 시작했어요.")
                elif t in ("/closeall", "/전체청산", "전체청산"):
                    self.st["paused"] = True
                    self.close_all()
                    self.say("⏸ 청산 후 신규 진입도 멈췄어요. 다시 시작: /재개")
                elif t in ("/help", "/start", "/도움말"):
                    self.say("명령어\n/상태 — 잔고·포지션 보기\n/정지 — 신규 진입 멈춤\n/재개 — 다시 시작\n/전체청산 — 모든 포지션 즉시 청산")
            except Exception as e:
                self.say(f"⚠️ 명령 처리 실패: {e}")
        save_state(self.st)

    # ── 한 번의 캔들 마감 처리 ──
    def cycle(self, syms, base_of):
        self.fx.sync_time()
        wallet, avail, _ = self.fx.balance()
        pos = self.fx.positions()
        self.manage(pos)
        can_trade = self.daily_guard(wallet) and not self.st.get("paused")
        slots = self.cfg["max_positions"] - len(pos)
        if not can_trade or slots <= 0:
            save_state(self.st)
            return

        from concurrent.futures import ThreadPoolExecutor
        cands = []
        tradable = [s for s in syms if s in self.fx.filters and s not in pos]
        with ThreadPoolExecutor(max_workers=self.cfg["max_workers"]) as ex:
            for sym, r in ex.map(lambda s: ba._safe_scan(s, self.cfg), tradable):
                if not r:
                    continue
                for side in ("buy", "sell"):
                    if r[f"{side}_score"] >= self.cfg["min_score"]:
                        cands.append((r[f"{side}_score"], sym, side, r))
        cands.sort(key=lambda x: -x[0])
        for score, sym, side, r in cands:
            if slots <= 0:
                break
            if sym in self.st["open"]:
                continue
            try:
                wallet, avail, _ = self.fx.balance()
                self.open(sym, side, r, wallet, avail)
                if sym in self.st["open"]:
                    slots -= 1
            except Exception as e:
                self.say(f"⚠️ {sym} 진입 실패\n{e}")
        ba.log(f"스캔 {len(tradable)}개, 후보 {len(cands)}개, 보유 {len(self.st['open'])}개")
        save_state(self.st)

    def run(self):
        wallet, avail = self.check()
        syms, base_of = ba.get_universe(self.cfg)
        self.st.setdefault("open", {})
        self.say(f"🤖 자동매매 시작\n잔고 {wallet:,.2f} USDT · {len(syms)}개 종목 · {self.cfg['interval']}봉\n"
                 f"1회 손실 {self.cfg['risk_per_trade_pct']}% · 최대 {self.cfg['max_positions']}포지션 · "
                 f"하루 한도 -{self.cfg['daily_loss_limit_pct']}%\n명령어: /상태 /정지 /재개 /전체청산")
        step = ba.INTERVAL_MS[self.cfg["interval"]] / 1000
        uni_at = time.time()
        next_run = 0
        while True:
            try:
                self.poll_commands()
                if time.time() >= next_run:
                    if time.time() - uni_at > 6 * 3600:
                        syms, base_of = ba.get_universe(self.cfg)
                        self.fx.load_filters()
                        uni_at = time.time()
                    self.cycle(syms, base_of)
                    now = time.time()
                    next_run = (now // step + 1) * step + 5
                elif int(time.time()) % 60 < 5 and self.st["open"]:
                    self.manage(self.fx.positions())  # 1분마다 청산·본전이동 확인
            except Exception as e:
                ba.log(f"오류: {e}")
                if time.time() - self.st.get("last_err", 0) > 1800:
                    self.st["last_err"] = time.time()
                    self.say(f"⚠️ 오류가 났지만 계속 실행 중이에요\n{e}")
                time.sleep(30)
            time.sleep(5)


def main():
    ap = argparse.ArgumentParser(description="바이낸스 선물 자동매매")
    ap.add_argument("--check", action="store_true", help="연결·잔고 점검만")
    ap.add_argument("--status", action="store_true", help="잔고·포지션 보기")
    ap.add_argument("--close-all", action="store_true", help="모든 포지션 즉시 청산")
    args = ap.parse_args()
    t = Trader()
    if args.check:
        w, a = t.check()
        t.say(f"✅ 바이낸스 연결 성공\n선물 잔고 {w:,.2f} USDT (사용 가능 {a:,.2f})")
        return
    t.check()
    if args.status:
        print(t.status_text())
        return
    if args.close_all:
        t.close_all()
        return
    t.run()


if __name__ == "__main__":
    main()
