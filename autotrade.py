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
    # ── 안드레아 웅거 볼린저 밴드 매매법 ──
    "interval": "1h",                 # 1시간봉 마감마다 분석 (영상: 스퀴즈 돌파는 1시간봉 이상)
    "bb_len": 20, "bb_k": 2.0,        # 볼린저 밴드 20, 2
    "stoch_k": 14, "stoch_smooth": 3, "stoch_d": 3,   # 스토캐스틱 14,3,3
    # 장세 구분 (영상: 밴드가 평평하거나 좁아지면 횡보장 / 넓어지며 기울면 추세장)
    "flat_slope_ratio": 0.25,         # 중심선 10봉 기울기 < 밴드폭×0.25 → '평평'
    # 횡보장 전략: 밴드 밖 → 안으로 복귀 + 스토캐스틱 과매도(20)/과매수(80) 크로스
    "range_os": 20, "range_ob": 80,
    "range_strong_os": 10, "range_strong_ob": 90,     # 🔥 극단(10/90)에서 크로스 = 강한 신호
    "range_min_rr": 0.5,              # 중심선(1차 목표)까지 거리가 손절폭의 0.5배 미만이면 진입 안 함
    "range_hold_hours": 24,
    # 스퀴즈 돌파 전략: 좁은 밴드 → 강한 봉이 밴드 밖 마감 + 스토캐스틱 50 위(롱)/아래(숏)
    "squeeze_pct": 20,                # 밴드폭이 최근 100봉 중 하위 20% = 스퀴즈
    "strong_body": 0.6,               # '강한 봉' = 몸통이 봉 전체의 60% 이상
    "strong_body_atr": 0.8,           #            그리고 몸통이 ATR의 0.8배 이상
    "squeeze_tp1_r": 2.0,             # 영상: 손익비 1:2에서 절반 익절
    "squeeze_strong_vol": 2.0,        # 🔥 돌파봉 거래량이 평균 2배 이상 = 강한 신호
    "squeeze_hold_hours": 72,
    # 공통
    "min_quote_volume_24h": 20000000, # 하루 거래대금 2,000만 달러 이상 코인만 (손절 밀림 방지)
    "max_signal_age_sec": 180,        # 봉 마감 후 3분이 지난 신호는 무시 (늦은 진입 방지)
    "trend_filter_4h": True,          # 4시간봉 큰 추세와 반대 방향 진입 금지
    "min_stop_pct": 1.5,              # 손절 폭 최소 1.5% (좁은 손절은 수수료에 깎임 — 1년 백테스트 기준)
    # 1년 백테스트(80코인)에서 손실이 컸던 부분 끄기
    "enable_range": False,            # 횡보장 반등: 1년간 PF 0.63 → 끔 (켜려면 True)
    "crypto_only": True,              # 주식·금·원유 등 선물 제외: PF 0.67 → 제외
    "reentry_cooldown_min": 180,      # 같은 종목은 청산 후 3시간 재진입 안 함
    "max_positions": 3,               # 동시에 들고 있을 최대 포지션(코인) 수
    "reserve_pct": 10.0,              # 총 자금의 10%는 항상 남겨둠 (증거금은 최대 90%까지)
    "daily_loss_limit_pct": 6.0,      # 하루 잔고가 6% 줄면 그날은 신규 진입 중단
    "move_stop_to_breakeven": True,   # 1차 익절 후 손절을 본전으로 (안전장치)
    "breakeven_buffer_pct": 0.15,     # 본전 손절은 진입가보다 0.15% 유리하게 (수수료만큼 보전)
    # ── 추가 매매 ──
    # 물타기(분할 진입): 처음엔 계획 수량의 60%만 진입 → 손절 방향으로 0.5R 밀리면 나머지 40% 추가.
    #   손절가는 그대로라 최악의 손실은 원래 계획(1R)보다 작은 0.8R.
    "scale_in_on_loss": True,
    "first_entry_ratio": 0.6,
    "add_on_loss_r": 0.5,
    # 불타기: 1차 익절 후 수익이 2R 이상이면 남은 수량의 50%를 1번 추가,
    #   손절을 새 평균 진입가(+수수료) 위로 올려서 추가분까지 손실 없이 보호.
    "pyramid_on_profit": True,
    "pyramid_trigger_r": 2.0,
    "pyramid_ratio": 0.5,
    # ── 연속 손실 시 자동으로 위험 줄이기 (이기면 바로 원래대로) ──
    "streak_risk_steps": [[2, 0.67], [4, 0.5]],   # 연속 2패 → 위험 ×0.67 (3%→2%), 연속 4패 → ×0.5 (3%→1.5%)
    # 계속 손실 나는 코인 차단
    "loss_streak_block": 2,           # 같은 코인이 연속 2번 손실이면
    "loss_block_days": 7,             # 7일 동안 그 코인은 진입 안 함
    # ── 위험 (기존과 동일) ──
    "risk_per_trade_pct": 3.0,        # 보통 신호: 손절 1번에 잔고의 3%
    "max_leverage": 30,
    "strong_risk_per_trade_pct": 5.0, # 🔥 강한 신호: 잔고의 5% (개수 제한 없음)
    "strong_max_leverage": 50,
    "new_account_lev_cap": 20,        # 신규 선물 계정 30일 동안 20배 제한
    "high_leverage_from": "2026-12-27T05:00:00+00:00",
}
TRADE_CONFIG_PATH = os.path.join(HERE, "trade_config.json")  # 있으면 위 값을 덮어씀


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
                "utype": s.get("underlyingType", "COIN"), "base": s.get("baseAsset", ""),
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

    def trailing(self, symbol, side, qty, callback_pct):
        return self.req("POST", "/fapi/v1/algoOrder", {
            "algoType": "CONDITIONAL", "symbol": symbol, "side": side, "type": "TRAILING_STOP_MARKET",
            "quantity": qty, "reduceOnly": "true", "callbackRate": f"{callback_pct:.1f}",
            "workingType": "MARK_PRICE"}, signed=True)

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


# ───────────────────────── 웅거 볼린저 전략 ─────────────────────────
def _sma(v, n):
    out = list(v)
    for i in range(n - 1, len(v)):
        out[i] = sum(v[i - n + 1:i + 1]) / n
    return out


def stochastic(h, l, c, k=14, ks=3, d=3):
    raw = [50.0] * len(c)
    for i in range(k - 1, len(c)):
        hh, ll = max(h[i - k + 1:i + 1]), min(l[i - k + 1:i + 1])
        raw[i] = 50.0 if hh == ll else (c[i] - ll) / (hh - ll) * 100
    K = _sma(raw, ks)
    return K, _sma(K, d)


def bands(c, n=20, k=2.0):
    up, mid, lo = [None] * len(c), [None] * len(c), [None] * len(c)
    for i in range(n - 1, len(c)):
        w = c[i - n + 1:i + 1]
        m = sum(w) / n
        sd = (sum((x - m) ** 2 for x in w) / n) ** 0.5
        up[i], mid[i], lo[i] = m + k * sd, m, m - k * sd
    return up, mid, lo


def trend_4h(kl):
    """1시간봉을 4시간봉으로 묶어 큰 추세 판단: +1 상승, -1 하락, 0 애매."""
    H4 = 4 * 3600 * 1000
    closes, last = [], None
    for x in kl:
        g = int(x[0]) // H4
        if g != last:
            closes.append(float(x[4]))
            last = g
        else:
            closes[-1] = float(x[4])
    if len(closes) < 25:
        return 0
    e = ba.ema(closes, 20)
    if closes[-1] > e[-1] and e[-1] > e[-4]:
        return 1
    if closes[-1] < e[-1] and e[-1] < e[-4]:
        return -1
    return 0


def unger_signals(kl, cfg):
    """마지막 마감봉에서 웅거 볼린저 신호를 찾는다."""
    n = len(kl)
    if n < 130:
        return []
    o = [float(x[1]) for x in kl]; h = [float(x[2]) for x in kl]
    l = [float(x[3]) for x in kl]; c = [float(x[4]) for x in kl]; v = [float(x[5]) for x in kl]
    up, mid, lo = bands(c, cfg["bb_len"], cfg["bb_k"])
    width = [(u - d) / m if m else 0 for u, d, m in zip(up[cfg["bb_len"]:], lo[cfg["bb_len"]:], mid[cfg["bb_len"]:])]
    width = [None] * cfg["bb_len"] + width
    K, D = stochastic(h, l, c, cfg["stoch_k"], cfg["stoch_smooth"], cfg["stoch_d"])
    a = ba.atr(h, l, c)[-1]
    i = n - 1
    sigs = []
    tr = trend_4h(kl) if cfg.get("trend_filter_4h") else 0

    # 장세 판단
    slope = abs(mid[i] - mid[i - 10]) / mid[i]
    flat = slope < cfg["flat_slope_ratio"] * width[i]
    narrowing = width[i] < width[i - 5]
    is_range = flat or narrowing

    # ── 스퀴즈 돌파 ──
    hist = sorted(width[i - 100:i])
    cut = hist[int(len(hist) * cfg["squeeze_pct"] / 100)]
    squeezed = min(width[i - 3:i]) <= cut
    body, rng = abs(c[i] - o[i]), h[i] - l[i]
    strong_candle = rng > 0 and body >= cfg["strong_body"] * rng and body >= cfg["strong_body_atr"] * a
    vavg = sum(v[i - 20:i]) / 20
    vx = v[i] / vavg if vavg else 0
    if squeezed and strong_candle:
        if c[i] > up[i] and c[i] > o[i] and K[i] > 50 and tr != -1:
            sigs.append({"kind": "squeeze", "side": "buy", "price": c[i], "sl": l[i], "strong": vx >= cfg["squeeze_strong_vol"],
                         "rank": vx, "reasons": ["스퀴즈 후 강한 양봉이 상단 밴드 돌파 마감",
                                                 f"스토캐스틱 {K[i]:.0f} (50 위)", f"거래량 평균의 {vx:.1f}배"]})
        if c[i] < lo[i] and c[i] < o[i] and K[i] < 50 and tr != 1:
            sigs.append({"kind": "squeeze", "side": "sell", "price": c[i], "sl": h[i], "strong": vx >= cfg["squeeze_strong_vol"],
                         "rank": vx, "reasons": ["스퀴즈 후 강한 음봉이 하단 밴드 돌파 마감",
                                                 f"스토캐스틱 {K[i]:.0f} (50 아래)", f"거래량 평균의 {vx:.1f}배"]})

    # ── 횡보장 반등 (추세장에서는 역추세 매매 안 함) ──
    if is_range and not sigs and cfg.get("enable_range", True):
        was_below = any(c[j] < lo[j] for j in range(i - 3, i))
        was_above = any(c[j] > up[j] for j in range(i - 3, i))
        cross_up = K[i] > D[i] and K[i - 1] <= D[i - 1]
        cross_dn = K[i] < D[i] and K[i - 1] >= D[i - 1]
        kmin, kmax = min(K[i - 1], K[i]), max(K[i - 1], K[i])
        if was_below and c[i] > lo[i] and cross_up and kmin < cfg["range_os"] and tr != -1:
            sl = min(l[i - 3:i + 1]) - 0.1 * a
            if (mid[i] - c[i]) >= cfg["range_min_rr"] * (c[i] - sl) > 0:
                sigs.append({"kind": "range", "side": "buy", "price": c[i], "sl": sl, "tp1": mid[i], "tp2": up[i],
                             "strong": kmin < cfg["range_strong_os"], "rank": 100 - kmin,
                             "reasons": ["횡보장 (밴드 평평/수축)", "하단 밴드 밖 → 안으로 복귀",
                                         f"스토캐스틱 과매도 골든크로스 ({kmin:.0f})"]})
        if was_above and c[i] < up[i] and cross_dn and kmax > cfg["range_ob"] and tr != 1:
            sl = max(h[i - 3:i + 1]) + 0.1 * a
            if (c[i] - mid[i]) >= cfg["range_min_rr"] * (sl - c[i]) > 0:
                sigs.append({"kind": "range", "side": "sell", "price": c[i], "sl": sl, "tp1": mid[i], "tp2": lo[i],
                             "strong": kmax > cfg["range_strong_ob"], "rank": kmax,
                             "reasons": ["횡보장 (밴드 평평/수축)", "상단 밴드 밖 → 안으로 복귀",
                                         f"스토캐스틱 과매수 데드크로스 ({kmax:.0f})"]})
    return sigs


def futures_klines(sym, interval, limit=300):
    """실제로 거래하는 선물 가격으로 신호를 계산 (현물 가격과 어긋나는 문제 방지)."""
    kl = ba.fapi_get("/fapi/v1/klines", {"symbol": sym, "interval": interval, "limit": min(limit, 1500)})
    if kl and int(kl[-1][6]) > int(time.time() * 1000):   # 아직 마감 안 된 봉 제거
        kl = kl[:-1]
    return kl


TRADFI_BASES = set("SOXL XAU SNDK NVDA SKHYNIX SOXS SPCX XAG MU KORU CL SKHY QQQ BZ SNXX INTC GOOGL MSTR TQQQ AMD SPY "
                   "EWY NBIS CRCL SAMSUNG DRAM MUU TSLA MRVL AAPL PAXG LITE SQQQ CRWV NATGAS ANTHROPIC "
                   "META AMZN MSFT COIN HOOD PLTR NFLX".split())


def futures_universe(cfg, filters):
    """선물 거래대금 기준으로 거래할 종목 목록 (1000PEPE 같은 선물 전용 이름도 포함)."""
    vol = {t["symbol"]: float(t["quoteVolume"]) for t in ba.fapi_get("/fapi/v1/ticker/24hr")}
    excl = set(cfg.get("exclude_symbols", []))
    if cfg.get("crypto_only"):
        excl |= {s for s, f in filters.items()
                 if f.get("utype", "COIN") != "COIN" or f.get("base") in TRADFI_BASES}
    syms = [s for s in filters if s.endswith(cfg["quote_asset"]) and s not in excl
            and vol.get(s, 0) >= cfg["min_quote_volume_24h"]
            and s[:-len(cfg["quote_asset"])] not in ba.STABLES]
    syms.sort(key=lambda s: -vol.get(s, 0))
    return syms, {}


def mid_band_now(kl, cfg):
    c = [float(x[4]) for x in kl]
    return c[-1], bands(c, cfg["bb_len"], cfg["bb_k"])[1][-1]


# ───────────────────────── 트레이더 ─────────────────────────
class Trader:
    def __init__(self):
        load_env()
        self.cfg = ba.load_config()
        self.cfg.update(TRADE_DEFAULTS)
        if os.path.exists(TRADE_CONFIG_PATH):
            with open(TRADE_CONFIG_PATH, encoding="utf-8") as f:
                self.cfg.update(json.load(f))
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
    def open(self, sym, sig, wallet, avail):
        c = self.cfg
        f = self.fx.filters[sym]
        side, kind, strong = sig["side"], sig["kind"], sig["strong"]
        d = 1 if side == "buy" else -1
        p = sig["price"]
        risk_pct = (c["strong_risk_per_trade_pct"] if strong else c["risk_per_trade_pct"]) * self.risk_mult()
        max_lev = c["strong_max_leverage"] if strong else c["max_leverage"]
        # 증거금 예산: 총 자금의 90%를 최대 포지션 수로 나눈 몫, 단 10% 예비금은 절대 건드리지 않음
        share = wallet * (1 - c["reserve_pct"] / 100) / c["max_positions"]
        spare = avail - wallet * c["reserve_pct"] / 100
        margin_cap = min(share, spare)
        if margin_cap <= 1:
            ba.log(f"{sym} 증거금 예산 부족으로 건너뜀")
            return
        # 손절 폭 = 전략이 정한 손절가까지 거리 (최소 min_stop_pct)
        stop_pct = max(abs(p - sig["sl"]) / p, c["min_stop_pct"] / 100)
        if stop_pct <= 0 or stop_pct > 0.15:
            return
        # 청산가가 손절가보다 충분히 멀도록: 레버리지 ≤ 1 / (손절폭 × 2.5)
        try:
            if datetime.now(timezone.utc) < datetime.fromisoformat(c["high_leverage_from"]):
                max_lev = min(max_lev, c["new_account_lev_cap"])
        except Exception:
            pass
        if time.time() < self.st.get("lev_cap_until", 0):   # 거래소가 고배율을 거절했으면 하루 동안 20배
            max_lev = min(max_lev, c["new_account_lev_cap"])
        notional = wallet * risk_pct / 100 / stop_pct
        need = int(notional / margin_cap) + 1          # 이 예산으로 이 크기를 잡는 데 필요한 레버리지
        lev = max(1, min(need, max_lev, int(1 / (stop_pct * 2.5)), self.fx.max_leverage(sym)))
        notional = min(notional, margin_cap * lev)
        if notional * stop_pct < wallet * risk_pct / 100 * 0.4:   # 목표 위험의 40%도 못 채우면 의미 없는 진입
            ba.log(f"{sym} 남은 증거금 예산이 작아 건너뜀")
            return
        qty = dec_floor(min(notional / p, f["max_qty"]), f["step"])
        if float(qty) < f["min_qty"] or float(qty) * p < f["min_notional"]:
            ba.log(f"{sym} 잔고 부족으로 건너뜀 (필요 최소 {f['min_notional']} USDT)")
            return

        try:
            self.fx.prepare(sym, lev)
        except BinanceError as e:
            if e.code != -4300 or lev <= c["new_account_lev_cap"]:
                raise
            # 계정 레버리지 제한 → 20배로 낮춰서 크기 다시 계산
            self.st["lev_cap_until"] = time.time() + 86400
            lev = c["new_account_lev_cap"]
            notional = min(notional, margin_cap * lev)
            qty = dec_floor(min(notional / p, f["max_qty"]), f["step"])
            if float(qty) < f["min_qty"] or float(qty) * p < f["min_notional"]:
                return
            self.fx.prepare(sym, lev)
        o_side, c_side = ("BUY", "SELL") if d == 1 else ("SELL", "BUY")
        add_qty = "0"
        if c.get("scale_in_on_loss"):
            first = dec_floor(float(qty) * c["first_entry_ratio"], f["step"])
            rest = dec_floor(float(qty) - float(first), f["step"])
            if all(float(x) >= f["min_qty"] and float(x) * p >= f["min_notional"] for x in (first, rest)):
                qty, add_qty = first, rest
        try:
            res = self.fx.market(sym, o_side, qty)
        except Exception as e:
            # 응답을 못 받아도 실제로는 체결됐을 수 있음 → 확인해서 손절 없는 포지션이면 바로 청산
            time.sleep(2)
            p = self.fx.positions().get(sym)
            if p:
                self.fx.market(sym, c_side, dec_floor(abs(p["amt"]), f["step"]), reduce=True)
                self.say(f"⚠️ {sym} 주문 응답 오류 → 체결된 포지션을 바로 청산했어요 (손절 없는 포지션 방지)\n{e}")
                return
            raise
        entry = float(res.get("avgPrice") or 0) or p
        filled = res.get("executedQty") or qty
        dist = entry * stop_pct
        sl = dec_round(entry - d * dist, f["tick"])
        if kind == "squeeze":
            tp1 = dec_round(entry + d * dist * c["squeeze_tp1_r"], f["tick"])
            tp2 = None                                   # 나머지는 중심선 이탈 시 정리
        else:
            tp1 = dec_round(sig["tp1"], f["tick"])       # 1차: 중심선
            tp2 = dec_round(sig["tp2"], f["tick"])       # 2차: 반대쪽 밴드
            if (float(tp1) - entry) * d <= 0:            # 이미 중심선을 넘어 체결됐으면 2차만
                tp1 = tp2

        # 손절 주문이 안 걸리면 즉시 청산 (손절 없는 포지션은 절대 두지 않음)
        try:
            sl_res = self.fx.algo(sym, c_side, "STOP_MARKET", sl, close=True)
        except Exception as e:
            self.fx.market(sym, c_side, filled, reduce=True)
            self.say(f"⚠️ {sym} 손절 주문 실패로 바로 청산했어요.\n{e}")
            return
        half = dec_floor(float(filled) / 2, f["step"])
        tp1_ok, tp1_algo = True, None
        try:
            if float(half) >= f["min_qty"] and float(half) * entry >= f["min_notional"]:
                tp1_algo = self.fx.algo(sym, c_side, "TAKE_PROFIT_MARKET", tp1, qty=half).get("algoId")
            else:
                tp1_ok = False
            if tp2 is not None:
                self.fx.algo(sym, c_side, "TAKE_PROFIT_MARKET", tp2, close=True)
            elif not tp1_ok:
                self.fx.algo(sym, c_side, "TAKE_PROFIT_MARKET", tp1, close=True)
        except Exception as e:
            self.say(f"⚠️ {sym} 익절 주문 일부 실패 (손절은 걸려 있어요)\n{e}")

        self.st["open"][sym] = {"side": side, "qty": float(filled), "entry": entry, "sl_algo": sl_res.get("algoId"),
                                "be_done": not tp1_ok, "since": int(time.time() * 1000), "tick": f["tick"],
                                "step": f["step"], "strong": strong, "stop_pct": stop_pct, "kind": kind,
                                "d": d, "dist": dist, "sl": float(sl), "tp1": tp1, "tp1_algo": tp1_algo,
                                "min_qty": f["min_qty"], "min_notional": f["min_notional"], "lev": lev,
                                "add_qty": float(add_qty), "added": float(add_qty) <= 0, "pyramided": False}
        save_state(self.st)
        label = "🟢 롱 진입" if d == 1 else "🔴 숏 진입"
        reasons = sig["reasons"]
        margin = float(filled) * entry / lev
        loss = float(filled) * dist + float(add_qty) * dist * (1 - c["add_on_loss_r"])
        real_risk = loss / wallet * 100 if wallet else 0
        name = "🚀 스퀴즈 돌파" if kind == "squeeze" else "📊 횡보장 반등"
        tier = f"{name} · " + ("🔥 강한 신호" if strong else "보통 신호") + f" · 손절 시 잔고의 {real_risk:.1f}%"
        self.say(f"{label}  {sym}  {lev}배\n{tier}\n"
                 + "\n".join(f"• {x}" for x in reasons)
                 + f"\n\n진입가   {entry:g}\n수량     {filled} (약 {float(filled) * entry:,.1f} USDT, 증거금 {margin:,.1f})"
                 + (f"\n추가 진입 {add_qty} @ {entry - d * dist * c['add_on_loss_r']:g} (0.5R 밀리면 물타기)" if float(add_qty) > 0 else "")
                 + f"\n손절가   {sl}  (최대 손실 약 {loss:,.2f} USDT)"
                 + (f"\n1차 익절 {tp1} (손익비 1:{c['squeeze_tp1_r']:g}, 절반)\n나머지: 1시간봉이 중심선 반대로 마감하면 정리"
                    if kind == "squeeze" else f"\n1차 익절 {tp1} (중심선, 절반)\n2차 익절 {tp2} (반대쪽 밴드)"))

    # ── 추가 매매 ──
    def _replace_tp1(self, sym, info, total):
        """수량이 바뀌면 1차 익절(절반) 주문을 새 수량에 맞춰 다시 건다."""
        if not info.get("tp1_algo") or info.get("be_done"):
            return
        c_side = "SELL" if info["d"] == 1 else "BUY"
        half = dec_floor(total / 2, info["step"])
        try:
            self.fx.cancel_algo(info["tp1_algo"])
        except Exception:
            pass
        info["tp1_algo"] = self.fx.algo(sym, c_side, "TAKE_PROFIT_MARKET", info["tp1"], qty=half).get("algoId")

    def add_more(self, sym, info, p):
        if "d" not in info or info.get("time_exit"):
            return                                            # 이전 버전에서 연 포지션은 건드리지 않음
        c, d, dist, mark = self.cfg, info["d"], info["dist"], p["mark"]
        if not mark or not dist:
            return
        move_r = d * (mark - info["entry"]) / dist            # +면 수익, -면 손실 (R 단위)
        o_side, c_side = ("BUY", "SELL") if d == 1 else ("SELL", "BUY")

        # 물타기: 0.5R 밀렸고 아직 손절 전 → 남겨둔 40% 추가 (손절가는 그대로)
        if (c.get("scale_in_on_loss") and not info["added"] and not info["be_done"]
                and move_r <= -c["add_on_loss_r"] and d * (mark - info["sl"]) > dist * 0.1):
            info["added"] = True                              # 실패해도 반복 시도하지 않음
            save_state(self.st)
            res = self.fx.market(sym, o_side, dec_floor(info["add_qty"], info["step"]))
            px = float(res.get("avgPrice") or 0) or mark
            pos = self.fx.positions().get(sym) or p
            info["qty"], info["entry"] = abs(pos["amt"]), pos["entry"]
            self._replace_tp1(sym, info, info["qty"])
            loss = abs(info["entry"] - info["sl"]) * info["qty"]
            self.say(f"➕ {sym} 물타기: {info['add_qty']:g} 추가 @ {px:g}\n평균 진입가 {info['entry']:g} · 손절가 그대로 {info['sl']:g}\n"
                     f"손절 시 손실 약 {loss:,.2f} USDT (처음 계획보다 작음)")
            return

        # 불타기: 1차 익절 후 2R 이상 → 남은 수량의 50% 추가, 손절을 새 평균가 위로
        if (c.get("pyramid_on_profit") and info["be_done"] and info.get("tp1_algo") and not info["pyramided"]
                and move_r >= c["pyramid_trigger_r"] and not self.st.get("paused") and not self.st.get("halted")):
            add = dec_floor(abs(p["amt"]) * c["pyramid_ratio"], info["step"])
            if float(add) < info["min_qty"] or float(add) * mark < info["min_notional"]:
                info["pyramided"] = True
                return
            wallet, avail, _ = self.fx.balance()
            if float(add) * mark / info["lev"] > avail - wallet * c["reserve_pct"] / 100:
                return                                        # 증거금 여유 없음
            info["pyramided"] = True
            save_state(self.st)
            res = self.fx.market(sym, o_side, add)
            px = float(res.get("avgPrice") or 0) or mark
            pos = self.fx.positions().get(sym) or p
            avg = pos["entry"]
            new_sl = dec_round(avg * (1 + d * c["breakeven_buffer_pct"] / 100), info["tick"])
            try:
                new = self.fx.algo(sym, c_side, "STOP_MARKET", new_sl, close=True)
            except Exception as e:                            # 새 손절을 못 걸면 추가분을 바로 되돌림
                self.fx.market(sym, c_side, add, reduce=True)
                self.say(f"⚠️ {sym} 불타기 후 손절 이동 실패 → 추가분 정리했어요\n{e}")
                return
            if info.get("sl_algo"):
                try:
                    self.fx.cancel_algo(info["sl_algo"])
                except Exception:
                    pass
            info.update(sl_algo=new.get("algoId"), sl=float(new_sl), qty=abs(pos["amt"]), entry=avg)
            self.say(f"🔥 {sym} 불타기: {add} 추가 @ {px:g} (수익 {move_r:.1f}R)\n"
                     f"새 평균 진입가 {avg:g} · 손절을 {new_sl}로 올려서 손실 없이 보호")

    # ── 코인별 성적: 연속 손실 코인 차단 ──
    def record_result(self, sym, pnl):
        rec = self.st.setdefault("coin_stats", {}).setdefault(sym, {"trades": 0, "pnl": 0.0, "streak": 0})
        rec["trades"] += 1
        rec["pnl"] = round(rec["pnl"] + pnl, 4)
        rec["streak"] = rec["streak"] + 1 if pnl < 0 else 0
        # 전체 연속 손실 → 위험 자동 조절
        before = self.risk_mult()
        self.st["loss_streak"] = self.st.get("loss_streak", 0) + 1 if pnl < 0 else 0
        after = self.risk_mult()
        if after != before:
            base, strong = self.cfg["risk_per_trade_pct"], self.cfg["strong_risk_per_trade_pct"]
            if after < before:
                self.say(f"🛡 {self.st['loss_streak']}번 연속 손실 → 1회 위험을 줄여요\n"
                         f"보통 {base * after:.1f}% / 🔥강한 {strong * after:.1f}% (이기면 바로 원래대로)")
            else:
                self.say(f"💪 수익 거래로 연속 손실 끝 → 1회 위험 원래대로 (보통 {base:g}% / 🔥강한 {strong:g}%)")
        if rec["streak"] >= self.cfg["loss_streak_block"]:
            rec["blocked_until"] = time.time() + self.cfg["loss_block_days"] * 86400
            rec["streak"] = 0
            self.say(f"🚫 {sym} {self.cfg['loss_streak_block']}번 연속 손실 → {self.cfg['loss_block_days']}일 동안 이 코인은 진입 안 해요\n"
                     f"이 코인 누적 손익 {rec['pnl']:+,.2f} USDT ({rec['trades']}회)")

    def risk_mult(self):
        """연속 손실 횟수에 따라 1회 위험을 줄이는 배수 (1.0 = 원래대로)."""
        n, m = self.st.get("loss_streak", 0), 1.0
        for need, mult in self.cfg.get("streak_risk_steps", []):
            if n >= need:
                m = mult
        return m

    def blocked(self):
        now = time.time()
        return {s for s, r in self.st.get("coin_stats", {}).items() if r.get("blocked_until", 0) > now}

    # ── 보유 포지션 관리 ──
    def manage(self, pos):
        for sym, info in list(self.st["open"].items()):
            p = pos.get(sym)
            if not p:  # 청산됨
                self.fx.cancel_all_algo(sym)
                pnl = self.fx.realized(sym, info["since"])
                emoji = "✅" if (pnl or 0) > 0 else "❌"
                self.say(f"{emoji} {sym} 포지션 종료" + (f"\n손익 {pnl:+,.2f} USDT (수수료 포함)" if pnl is not None else ""))
                if pnl is not None:
                    self.record_result(sym, pnl)
                del self.st["open"][sym]
                self.st.setdefault("recent", {})[sym] = time.time()
                continue
            # 시간 초과 → 시장가 청산 (스캘핑은 오래 들고 있지 않음)
            held_min = (time.time() * 1000 - info["since"]) / 60000
            limit_min = 60 * (self.cfg["squeeze_hold_hours"] if info.get("kind") == "squeeze" else self.cfg["range_hold_hours"])
            if held_min > limit_min and not info.get("time_exit"):
                try:
                    self.fx.cancel_all_algo(sym)
                    self.fx.market(sym, "SELL" if p["amt"] > 0 else "BUY",
                                   dec_floor(abs(p["amt"]), info.get("step", "0.001")), reduce=True)
                    info["time_exit"] = True
                    self.say(f"⏱ {sym} {limit_min}분이 지나 시장가로 정리했어요")
                except Exception as e:
                    ba.log(f"{sym} 시간 청산 실패: {e}")
                continue
            # 1차 익절 체결 → 손절을 본전으로
            if (self.cfg["move_stop_to_breakeven"] and not info["be_done"]
                    and abs(p["amt"]) < info["qty"] * 0.95):
                c_side = "SELL" if info["side"] == "buy" else "BUY"
                d = 1 if info["side"] == "buy" else -1
                be = dec_round(info["entry"] * (1 + d * self.cfg["breakeven_buffer_pct"] / 100), info["tick"])
                try:
                    new = self.fx.algo(sym, c_side, "STOP_MARKET", be, close=True)
                    if info.get("sl_algo"):
                        try:
                            self.fx.cancel_algo(info["sl_algo"])
                        except Exception:
                            pass
                    info.update(sl_algo=new.get("algoId"), be_done=True)
                    msg = f"🔒 {sym} 1차 익절 완료 → 손절가를 본전({be})으로 옮겼어요"
                    if info.get("kind") == "squeeze":
                        msg += "\n📈 나머지는 1시간봉이 중심선 반대로 마감할 때 정리해요"
                    self.say(msg)
                except Exception as e:
                    ba.log(f"{sym} 본전 이동 실패: {e}")
            # 추가 매매 (물타기 / 불타기)
            try:
                self.add_more(sym, info, p)
            except Exception as e:
                ba.log(f"{sym} 추가 매매 실패: {e}")
        # 수동으로 연 포지션 등 봇이 모르는 포지션은 건드리지 않음
        save_state(self.st)

    def mid_exits(self, pos):
        """스퀴즈 돌파: 1차 익절 후 남은 물량은 1시간봉이 중심선 반대로 마감하면 정리 (영상 규칙)."""
        for sym, info in list(self.st["open"].items()):
            p = pos.get(sym)
            if not p or info.get("kind") != "squeeze" or not info.get("be_done") or info.get("time_exit"):
                continue
            try:
                close, mid = mid_band_now(futures_klines(sym, self.cfg["interval"], 60), self.cfg)
                if (info["side"] == "buy" and close < mid) or (info["side"] == "sell" and close > mid):
                    self.fx.cancel_all_algo(sym)
                    self.fx.market(sym, "SELL" if p["amt"] > 0 else "BUY",
                                   dec_floor(abs(p["amt"]), info.get("step", "0.001")), reduce=True)
                    info["time_exit"] = True
                    self.say(f"📉 {sym} 중심선 이탈 → 나머지 물량 정리했어요")
            except Exception as e:
                ba.log(f"{sym} 중심선 확인 실패: {e}")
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
        if self.risk_mult() < 1:
            lines.append(f"🛡 연속 손실 {self.st.get('loss_streak', 0)}번 → 위험 {self.risk_mult() * 100:.0f}%로 축소 중")
        bl = self.blocked()
        if bl:
            lines.append("🚫 차단 중인 코인: " + ", ".join(sorted(bl)))
        stats = sorted(self.st.get("coin_stats", {}).items(), key=lambda x: x[1]["pnl"])[:5]
        if stats and stats[0][1]["pnl"] < 0:
            lines.append("손실 큰 코인: " + ", ".join(f"{s} {r['pnl']:+,.1f}" for s, r in stats if r["pnl"] < 0))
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
        self.mid_exits(pos)
        can_trade = self.daily_guard(wallet) and not self.st.get("paused")
        slots = self.cfg["max_positions"] - len(pos)
        if not can_trade or slots <= 0:
            save_state(self.st)
            return

        from concurrent.futures import ThreadPoolExecutor
        cands = []
        recent = self.st.get("recent", {})
        cool = self.cfg["reentry_cooldown_min"] * 60
        for s_ in [k for k, t in recent.items() if time.time() - t > cool]:
            del recent[s_]
        blocked = self.blocked()
        tradable = [s for s in syms if s in self.fx.filters and s not in pos and s not in recent and s not in blocked]
        def scan(sym):
            try:
                kl = futures_klines(sym, self.cfg["interval"], 300)
                if not kl or time.time() * 1000 - int(kl[-1][6]) > self.cfg["max_signal_age_sec"] * 1000:
                    return sym, []                       # 봉 마감 후 너무 늦었으면 진입 안 함
                return sym, unger_signals(kl, self.cfg)
            except Exception as e:
                ba.log(f"{sym} 분석 실패: {e}")
                return sym, []
        with ThreadPoolExecutor(max_workers=self.cfg["max_workers"]) as ex:
            for sym, sigs in ex.map(scan, tradable):
                for sg in sigs:
                    cands.append((sg["strong"], sg["rank"], sym, sg))
        cands.sort(key=lambda x: (not x[0], -x[1]))     # 강한 신호 먼저
        for _, _, sym, sig in cands:
            if slots <= 0:
                break
            if sym in self.st["open"]:
                continue
            try:
                wallet, avail, _ = self.fx.balance()
                self.open(sym, sig, wallet, avail)
                if sym in self.st["open"]:
                    slots -= 1
            except BinanceError as e:
                self.say(f"⚠️ {sym} 진입 실패\n{e}")
                if e.code in (-4168, -2015, -2019, -4046) or e.status in (401, 451):
                    break  # 계정 설정 문제는 같은 오류가 반복되니 이번 회차는 중단
            except Exception as e:
                self.say(f"⚠️ {sym} 진입 실패\n{e}")
        ba.log(f"스캔 {len(tradable)}개, 후보 {len(cands)}개, 보유 {len(self.st['open'])}개")
        save_state(self.st)

    def run(self):
        wallet, avail = self.check()
        syms, base_of = futures_universe(self.cfg, self.fx.filters)
        self.st.setdefault("open", {})
        self.say(f"🤖 자동매매 시작\n잔고 {wallet:,.2f} USDT · {len(syms)}개 종목 · {self.cfg['interval']}봉\n"
                 + ("📊 횡보장 반등 + 🚀 스퀴즈 돌파" if self.cfg.get("enable_range", True) else "🚀 스퀴즈 돌파만")
                 + (" · 코인만 (주식·원자재 제외)" if self.cfg.get("crypto_only") else "") + "\n"
                 f"손절 시 위험: 보통 {self.cfg['risk_per_trade_pct']:g}% / 🔥강한 {self.cfg['strong_risk_per_trade_pct']:g}%\n"
                 f"최대 {self.cfg['max_positions']}포지션 · 증거금 최대 {100 - self.cfg['reserve_pct']:g}% · "
                 f"하루 한도 -{self.cfg['daily_loss_limit_pct']}%\n명령어: /상태 /정지 /재개 /전체청산")
        step = ba.INTERVAL_MS[self.cfg["interval"]] / 1000
        uni_at = time.time()
        next_run = 0
        while True:
            try:
                self.poll_commands()
                if time.time() >= next_run:
                    if time.time() - uni_at > 6 * 3600:
                        self.fx.load_filters()
                        syms, base_of = futures_universe(self.cfg, self.fx.filters)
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


# ───────────────────────── 백테스트 ─────────────────────────
def fetch_hist(sym, interval, bars):
    out, end = [], None
    while len(out) < bars:
        prm = {"symbol": sym, "interval": interval, "limit": 1000}
        if end:
            prm["endTime"] = end
        try:
            if sym in ba.FUTURES_ONLY:
                kl = ba.fapi_get("/fapi/v1/klines", prm)
            else:
                kl = ba.binance_get("/api/v3/klines", prm)
        except Exception:
            break
        if not kl:
            break
        out = kl + out
        end = int(kl[0][0]) - 1
        if len(kl) < 1000:
            break
    now = int(time.time() * 1000)
    if out and int(out[-1][6]) > now:
        out = out[:-1]
    return out[-bars:]


def simulate(kl, cfg, fee=0.0005, slip=0.0005):
    """웅거 전략을 과거 봉에 그대로 적용. 결과는 R(손절 1번 = -1R) 단위."""
    trades, i, n, W = [], 150, len(kl), 150
    while i < n - 1:
        sigs = unger_signals(kl[i - W + 1:i + 1], cfg)
        if not sigs:
            i += 1
            continue
        sg = sigs[0]
        d = 1 if sg["side"] == "buy" else -1
        entry = sg["price"] * (1 + d * slip)
        stop_pct = max(abs(entry - sg["sl"]) / entry, cfg["min_stop_pct"] / 100)
        if stop_pct > 0.15:
            i += 1
            continue
        dist = entry * stop_pct
        sl = entry - d * dist
        if sg["kind"] == "squeeze":
            tp1, tp2, hold = entry + d * dist * cfg["squeeze_tp1_r"], None, cfg["squeeze_hold_hours"]
        else:
            tp1, tp2, hold = sg["tp1"], sg["tp2"], cfg["range_hold_hours"]
            if (tp1 - entry) * d <= 0:
                tp1 = tp2
        left, pnl_r, be, j = 1.0, 0.0, False, i + 1
        R = lambda px: d * (px - entry) / dist
        while j < n and j <= i + hold:
            hi, lo_, cl = float(kl[j][2]), float(kl[j][3]), float(kl[j][4])
            adverse = lo_ if d == 1 else hi
            favor = hi if d == 1 else lo_
            if (adverse - sl) * d <= 0:                       # 손절(또는 본전) — 같은 봉이면 손절 우선
                pnl_r += left * R(sl * (1 - d * slip)); left = 0
                break
            if not be and (favor - tp1) * d >= 0:             # 1차 익절 절반 → 본전 이동
                pnl_r += 0.5 * R(tp1); left = 0.5; be = True; sl = entry
            if tp2 is not None and (favor - tp2) * d >= 0:    # 횡보장 2차 익절
                pnl_r += left * R(tp2); left = 0
                break
            if sg["kind"] == "squeeze" and be:                # 스퀴즈: 중심선 반대로 마감하면 정리
                _, mid = mid_band_now(kl[j - W + 1:j + 1], cfg)
                if (cl - mid) * d < 0:
                    pnl_r += left * R(cl * (1 - d * slip)); left = 0
                    break
            j += 1
        if left > 0:                                          # 보유 시간 초과
            px = float(kl[min(j, n - 1)][4])
            pnl_r += left * R(px * (1 - d * slip))
        pnl_r -= 2 * fee / stop_pct                           # 수수료(진입+청산)를 R로 환산
        trades.append({"t": int(kl[i][0]), "kind": sg["kind"], "strong": sg["strong"], "r": pnl_r})
        i = j + 1
    return trades


def backtest(top=30, bars=2000):
    load_env()
    cfg = ba.load_config()
    cfg.update(TRADE_DEFAULTS)
    if os.path.exists(TRADE_CONFIG_PATH):
        with open(TRADE_CONFIG_PATH, encoding="utf-8") as f:
            cfg.update(json.load(f))
    syms, _ = ba.get_universe(cfg)
    syms = syms[:top]
    days = bars / 24
    ba.tg_send(cfg, f"🧪 백테스트 시작: 거래대금 상위 {len(syms)}개 종목 · 1시간봉 약 {days:.0f}일\n몇 분 걸려요…")
    allt = []
    for k, sym in enumerate(syms):
        try:
            kl = fetch_hist(sym, cfg["interval"], bars)
            tr = simulate(kl, cfg)
            allt += tr
            ba.log(f"[{k + 1}/{len(syms)}] {sym}: {len(tr)}회 {sum(t['r'] for t in tr):+.1f}R")
        except Exception as e:
            ba.log(f"{sym} 실패: {e}")
    allt.sort(key=lambda t: t["t"])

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
        return (f"{name}: {len(ts)}회 · 승률 {len(wins) / len(ts) * 100:.0f}% · "
                f"평균 {tot / len(ts):+.2f}R · 합계 {tot:+.1f}R · PF {pf:.2f} · 최대낙폭 {mdd:.1f}R")

    risk = cfg["risk_per_trade_pct"]
    tot = sum(t["r"] for t in allt)
    per_trade = tot / len(allt) if allt else 0
    verdict = ("✅ 플러스 — 소액으로 실전 가능" if per_trade > 0.1 else
               "⚠️ 거의 본전 — 수수료·미끄러짐에 지기 쉬움" if per_trade > -0.05 else
               "❌ 마이너스 — 이 설정으로 실전 매매 비추천")
    msg = ("🧪 백테스트 결과 (웅거 볼린저, 수수료·미끄러짐 포함)\n"
           f"기간 약 {days:.0f}일 · 상위 {len(syms)}개 종목\n\n"
           + "\n".join([stats(allt, "전체"),
                        stats([t for t in allt if t["kind"] == "range"], "📊 횡보장"),
                        stats([t for t in allt if t["kind"] == "squeeze"], "🚀 스퀴즈"),
                        stats([t for t in allt if t["strong"]], "🔥 강한 신호")])
           + f"\n\n1R = 손절 1번 (보통 {risk:g}%). 합계 {tot:+.1f}R ≈ 잔고 {tot * risk:+.0f}% (포지션 겹침 무시한 단순 합)\n"
           f"판정: {verdict}")
    print(msg)
    ba.tg_send(cfg, msg)


def main():
    ap = argparse.ArgumentParser(description="바이낸스 선물 자동매매")
    ap.add_argument("--check", action="store_true", help="연결·잔고 점검만")
    ap.add_argument("--status", action="store_true", help="잔고·포지션 보기")
    ap.add_argument("--close-all", action="store_true", help="모든 포지션 즉시 청산")
    ap.add_argument("--backtest", action="store_true", help="과거 데이터로 전략 검증 (텔레그램으로 결과)")
    ap.add_argument("--top", type=int, default=30)
    ap.add_argument("--bars", type=int, default=2000)
    args = ap.parse_args()
    if args.backtest:
        return backtest(args.top, args.bars)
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
