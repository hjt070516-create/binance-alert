#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
바이낸스 전 종목 실시간 시그널 알리미 → 텔레그램(휴대폰) 푸시 알림

- 바이낸스 공개 시세 API만 사용 (API 키 불필요, 주문 기능 없음 → 계정 안전)
- 거래대금 기준으로 걸러낸 USDT 현물 전 종목을 캔들 마감마다 분석
- RSI / MACD / 볼린저밴드 / EMA / 거래량 / ATR 조합으로 점수화
- 점수가 기준 이상이면 진입가·손절가·목표가와 함께 텔레그램으로 알림
- 표준 라이브러리만 사용 (pip 설치 불필요)

사용법:
  python3 binance_alert.py --get-chat-id      # 텔레그램 chat_id 확인
  python3 binance_alert.py --test-telegram    # 알림 테스트
  python3 binance_alert.py --backtest BTCUSDT ETHUSDT SOLUSDT   # 과거 성과 확인
  python3 binance_alert.py                    # 실시간 감시 시작

※ 투자 조언이 아닙니다. 신호는 확률적 참고 자료이며 손실이 날 수 있습니다.
"""
import argparse
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "config.json")

DEFAULT_CONFIG = {
    "telegram_bot_token": "",
    "telegram_chat_id": "",
    "quote_asset": "USDT",
    "interval": "15m",
    "min_quote_volume_24h": 300000,   # 거래가 거의 없는 죽은 종목만 제외
    "min_score": 3,
    "alert_buy": True,
    "alert_sell": True,
    "cooldown_minutes": 120,
    "atr_stop_mult": 1.5,
    "atr_target_mult": 3.5,
    "volume_spike_mult": 2.5,
    "max_workers": 8,
    "exclude_symbols": [],
    "trade_mode": "futures",   # "futures" = 롱/숏 알림, "spot" = 매수/익절 알림
    "max_leverage": 10,        # 알림에 표시할 레버리지 상한
    "max_loss_pct": 15,        # 손절 시 원금 손실을 이 % 안으로 맞추는 레버리지 계산
    "include_futures_only": True,  # 선물에만 있는 종목(주식·금 등)도 포함
}

API_BASES = [
    "https://api.binance.com",
    "https://api1.binance.com",
    "https://api2.binance.com",
    "https://api3.binance.com",
    "https://data-api.binance.vision",
]

STABLES = {"USDC", "FDUSD", "TUSD", "USDP", "DAI", "BUSD", "EUR", "AEUR", "EURI",
           "USDE", "PYUSD", "XUSD", "USD1", "BFUSD", "TRY", "BRL", "GBP"}

INTERVAL_MS = {
    "1m": 60_000, "3m": 180_000, "5m": 300_000, "15m": 900_000, "30m": 1_800_000,
    "1h": 3_600_000, "2h": 7_200_000, "4h": 14_400_000, "6h": 21_600_000,
    "8h": 28_800_000, "12h": 43_200_000, "1d": 86_400_000,
}


# ───────────────────────── 공통 ─────────────────────────
def log(msg):
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    if os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH, encoding="utf-8") as f:
            cfg.update(json.load(f))
    # 환경변수가 있으면 우선
    cfg["telegram_bot_token"] = os.environ.get("TG_TOKEN", cfg["telegram_bot_token"])
    cfg["telegram_chat_id"] = os.environ.get("TG_CHAT_ID", cfg["telegram_chat_id"])
    if cfg["interval"] not in INTERVAL_MS:
        sys.exit(f"interval 값이 잘못되었습니다: {cfg['interval']}")
    return cfg


_good_base = [API_BASES[0]]


def binance_get(path, params=None, timeout=15):
    """여러 바이낸스 엔드포인트를 돌아가며 시도."""
    qs = ("?" + urllib.parse.urlencode(params)) if params else ""
    bases = _good_base + [b for b in API_BASES if b != _good_base[0]]
    last_err = None
    for base in bases:
        try:
            req = urllib.request.Request(base + path + qs, headers={"User-Agent": "signal-alert/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = json.loads(r.read().decode())
            _good_base[0] = base
            return data
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code in (418, 429):  # 요청 과다 → 잠시 대기
                retry = int(e.headers.get("Retry-After", "30"))
                log(f"요청 제한 감지, {retry}초 대기")
                time.sleep(retry)
            elif e.code == 400:
                raise
        except Exception as e:  # 네트워크 오류 → 다음 엔드포인트
            last_err = e
    raise RuntimeError(f"바이낸스 API 접속 실패: {last_err}")


# ───────────────────────── 텔레그램 ─────────────────────────
def tg_send(cfg, text):
    token, chat = cfg["telegram_bot_token"], cfg["telegram_chat_id"]
    if not token or not chat:
        print("\n" + text + "\n", flush=True)  # 미설정 시 화면 출력만
        return False
    data = urllib.parse.urlencode({
        "chat_id": chat, "text": text, "disable_web_page_preview": "true",
    }).encode()
    try:
        urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data=data, timeout=15)
        return True
    except Exception as e:
        log(f"텔레그램 전송 실패: {e}")
        return False


def tg_get_chat_id(cfg):
    token = cfg["telegram_bot_token"]
    if not token:
        sys.exit("config.json에 telegram_bot_token을 먼저 넣어주세요.")
    with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/getUpdates", timeout=15) as r:
        data = json.loads(r.read().decode())
    ids = {}
    for u in data.get("result", []):
        msg = u.get("message") or u.get("channel_post") or {}
        chat = msg.get("chat")
        if chat:
            ids[chat["id"]] = chat.get("username") or chat.get("title") or chat.get("first_name")
    if not ids:
        print("메시지를 찾지 못했습니다. 텔레그램에서 내 봇에게 아무 메시지나 보낸 뒤 다시 실행하세요.")
    for cid, name in ids.items():
        print(f"chat_id = {cid}   ({name})")


# ───────────────────────── 지표 계산 ─────────────────────────
def ema(vals, n):
    k = 2 / (n + 1)
    out = [vals[0]]
    for v in vals[1:]:
        out.append(v * k + out[-1] * (1 - k))
    return out


def rsi(closes, n=14):
    out = [50.0] * len(closes)
    if len(closes) <= n:
        return out
    gains = losses = 0.0
    for i in range(1, n + 1):
        d = closes[i] - closes[i - 1]
        gains += max(d, 0)
        losses += max(-d, 0)
    ag, al = gains / n, losses / n
    out[n] = 100 if al == 0 else 100 - 100 / (1 + ag / al)
    for i in range(n + 1, len(closes)):
        d = closes[i] - closes[i - 1]
        ag = (ag * (n - 1) + max(d, 0)) / n
        al = (al * (n - 1) + max(-d, 0)) / n
        out[i] = 100 if al == 0 else 100 - 100 / (1 + ag / al)
    return out


def macd_hist(closes, fast=12, slow=26, sig=9):
    m = [a - b for a, b in zip(ema(closes, fast), ema(closes, slow))]
    s = ema(m, sig)
    return [a - b for a, b in zip(m, s)]


def bollinger(closes, n=20, k=2.0):
    up, lo = [None] * len(closes), [None] * len(closes)
    for i in range(n - 1, len(closes)):
        w = closes[i - n + 1:i + 1]
        mean = sum(w) / n
        sd = (sum((x - mean) ** 2 for x in w) / n) ** 0.5
        up[i], lo[i] = mean + k * sd, mean - k * sd
    return up, lo


def atr(highs, lows, closes, n=14):
    trs = [highs[0] - lows[0]]
    for i in range(1, len(closes)):
        trs.append(max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1])))
    out = [trs[0]]
    for t in trs[1:]:
        out.append((out[-1] * (n - 1) + t) / n)
    return out


class Indicators:
    def __init__(self, kl):
        self.o = [float(k[1]) for k in kl]
        self.h = [float(k[2]) for k in kl]
        self.l = [float(k[3]) for k in kl]
        self.c = [float(k[4]) for k in kl]
        self.v = [float(k[5]) for k in kl]
        self.t = [int(k[0]) for k in kl]
        self.rsi = rsi(self.c)
        self.hist = macd_hist(self.c)
        self.bb_up, self.bb_lo = bollinger(self.c)
        self.atr = atr(self.h, self.l, self.c)
        self.e20, self.e50, self.e200 = ema(self.c, 20), ema(self.c, 50), ema(self.c, 200)


def evaluate(ind, i, cfg):
    """i번째(마감된) 캔들에서 매수/매도 점수와 근거를 계산."""
    if i < 210:
        return None
    c, o = ind.c, ind.o
    buy, sell = [], []
    bull = c[i] > o[i]
    bear = c[i] < o[i]

    # 1) RSI 과매도 탈출 / 과매수 이탈 (최근 3캔들 이내)
    for k in range(3):
        j = i - k
        if ind.rsi[j - 1] < 30 <= ind.rsi[j]:
            buy.append(f"RSI 과매도 탈출({ind.rsi[i]:.0f})")
            break
    for k in range(3):
        j = i - k
        if ind.rsi[j - 1] > 70 >= ind.rsi[j]:
            sell.append(f"RSI 과매수 이탈({ind.rsi[i]:.0f})")
            break

    # 2) MACD 히스토그램 전환
    if ind.hist[i - 1] < 0 <= ind.hist[i]:
        buy.append("MACD 골든크로스")
    if ind.hist[i - 1] > 0 >= ind.hist[i]:
        sell.append("MACD 데드크로스")

    # 3) 볼린저밴드 하단 반등 / 상단 저항
    if min(ind.l[i - 2:i + 1]) <= ind.bb_lo[i] < c[i] and bull:
        buy.append("볼린저 하단 반등")
    if max(ind.h[i - 2:i + 1]) >= ind.bb_up[i] > c[i] and bear:
        sell.append("볼린저 상단 저항")

    # 4) 거래량 급증
    avg_v = sum(ind.v[i - 20:i]) / 20
    if avg_v > 0 and ind.v[i] >= cfg["volume_spike_mult"] * avg_v:
        ratio = ind.v[i] / avg_v
        if bull:
            buy.append(f"거래량 급증 양봉(x{ratio:.1f})")
        elif bear:
            sell.append(f"거래량 급증 음봉(x{ratio:.1f})")

    # 5) EMA 20/50 크로스
    if ind.e20[i - 1] <= ind.e50[i - 1] and ind.e20[i] > ind.e50[i]:
        buy.append("EMA20/50 골든크로스")
    if ind.e20[i - 1] >= ind.e50[i - 1] and ind.e20[i] < ind.e50[i]:
        sell.append("EMA20/50 데드크로스")

    # 6) 큰 추세 (EMA200) — 단독으로는 알림 안 함, 가점만
    trend_up = c[i] > ind.e200[i]
    buy_score = len(buy) + (1 if (buy and trend_up) else 0)
    sell_score = len(sell) + (1 if (sell and not trend_up) else 0)
    if buy and trend_up:
        buy.append("상승 추세(EMA200 위)")
    if sell and not trend_up:
        sell.append("하락 추세(EMA200 아래)")

    return {"buy_score": buy_score, "buy": buy, "sell_score": sell_score, "sell": sell,
            "price": c[i], "atr": ind.atr[i], "rsi": ind.rsi[i], "time": ind.t[i]}


# ───────────────────────── 데이터 ─────────────────────────
FUTURES_ONLY = set()   # 현물에는 없고 선물(주식·금·지수 등 포함)에만 있는 종목
FAPI_BASE = "https://fapi.binance.com"


def fapi_get(path, params=None, timeout=15):
    qs = ("?" + urllib.parse.urlencode(params)) if params else ""
    req = urllib.request.Request(FAPI_BASE + path + qs, headers={"User-Agent": "signal-alert/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def get_universe(cfg):
    """바이낸스 현물 USDT 전 종목 + 선물에만 있는 종목(접속 가능할 때)."""
    info = binance_get("/api/v3/exchangeInfo", {"permissions": "SPOT"})
    base_of = {}
    for s in info["symbols"]:
        if (s["status"] == "TRADING" and s["quoteAsset"] == cfg["quote_asset"]
                and s.get("isSpotTradingAllowed", True)):
            b = s["baseAsset"]
            if b in STABLES or b.endswith(("UP", "DOWN", "BULL", "BEAR")):
                continue
            if s["symbol"] in cfg["exclude_symbols"]:
                continue
            base_of[s["symbol"]] = b
    tick = binance_get("/api/v3/ticker/24hr", {"type": "MINI"})
    vol = {t["symbol"]: float(t["quoteVolume"]) for t in tick}

    # 선물 전용 종목 (주식·원자재 무기한 선물 등). 막혀 있는 지역이면 건너뜀.
    FUTURES_ONLY.clear()
    if cfg.get("include_futures_only", True):
        try:
            finfo = fapi_get("/fapi/v1/exchangeInfo")
            ftick = {t["symbol"]: float(t["quoteVolume"]) for t in fapi_get("/fapi/v1/ticker/24hr")}
            for s in finfo["symbols"]:
                sym = s["symbol"]
                if (s.get("status") == "TRADING" and s.get("contractType") == "PERPETUAL"
                        and s.get("quoteAsset") == cfg["quote_asset"] and sym not in base_of
                        and sym not in cfg["exclude_symbols"] and s.get("baseAsset") not in STABLES):
                    base_of[sym] = s["baseAsset"]
                    vol[sym] = ftick.get(sym, 0)
                    FUTURES_ONLY.add(sym)
            log(f"선물 전용 종목 {len(FUTURES_ONLY)}개 추가")
        except Exception as e:
            log(f"선물 전용 종목은 이 서버에서 불러올 수 없어 건너뜁니다 ({e})")

    syms = [s for s in base_of if vol.get(s, 0) >= cfg["min_quote_volume_24h"]]
    syms.sort(key=lambda s: -vol.get(s, 0))
    return syms, base_of


def get_closed_klines(symbol, interval, limit=300):
    if symbol in FUTURES_ONLY:
        kl = fapi_get("/fapi/v1/klines", {"symbol": symbol, "interval": interval, "limit": min(limit, 1500)})
    else:
        kl = binance_get("/api/v3/klines", {"symbol": symbol, "interval": interval, "limit": limit})
    now = int(time.time() * 1000)
    if kl and int(kl[-1][6]) > now:  # 아직 마감 안 된 캔들 제거
        kl = kl[:-1]
    return kl


# ───────────────────────── 알림 메시지 ─────────────────────────
def fmt_price(p):
    if p >= 100:
        return f"{p:,.2f}"
    if p >= 1:
        return f"{p:,.4f}"
    return f"{p:.8f}".rstrip("0")


def build_message(symbol, base, side, r, cfg):
    p, a = r["price"], r["atr"]
    quote = cfg["quote_asset"]
    if cfg.get("trade_mode", "futures") == "futures":
        return build_futures_message(symbol, side, r, cfg)
    link = f"https://www.binance.com/ko/trade/{base}_{quote}?type=spot"
    if side == "buy":
        sl, tp = p - cfg["atr_stop_mult"] * a, p + cfg["atr_target_mult"] * a
        head = f"🟢 매수 신호  {symbol}  (점수 {r['buy_score']})"
        reasons = r["buy"]
        plan = (f"진입가  {fmt_price(p)}\n"
                f"손절가  {fmt_price(sl)}  ({(sl / p - 1) * 100:+.2f}%)\n"
                f"목표가  {fmt_price(tp)}  ({(tp / p - 1) * 100:+.2f}%)")
    else:
        head = f"🔴 매도/익절 신호  {symbol}  (점수 {r['sell_score']})"
        reasons = r["sell"]
        plan = f"현재가  {fmt_price(p)}\n보유 중이면 익절·비중 축소 고려"
    return (f"{head}\n⏱ {cfg['interval']}봉 마감 기준\n\n"
            + "\n".join(f"• {x}" for x in reasons)
            + f"\n\n{plan}\n\n{link}")


def build_futures_message(symbol, side, r, cfg):
    """선물용: 매수 신호 → 롱 진입, 매도 신호 → 숏 진입 (손절·목표가 포함)."""
    p, a = r["price"], r["atr"]
    sm, tm = cfg["atr_stop_mult"], cfg["atr_target_mult"]
    if side == "buy":
        head = f"🟢 롱(LONG) 진입 신호  {symbol}  (점수 {r['buy_score']})"
        reasons = r["buy"]
        sl, tp1, tp2 = p - sm * a, p + tm * a / 2, p + tm * a
    else:
        head = f"🔴 숏(SHORT) 진입 신호  {symbol}  (점수 {r['sell_score']})"
        reasons = r["sell"]
        sl, tp1, tp2 = p + sm * a, p - tm * a / 2, p - tm * a
    risk = abs(sl / p - 1) * 100
    lev = max(1, min(cfg.get("max_leverage", 10), int(cfg.get("max_loss_pct", 15) / risk))) if risk else 1
    plan = (f"진입가   {fmt_price(p)}\n"
            f"손절가   {fmt_price(sl)}  ({(sl / p - 1) * 100:+.2f}%)\n"
            f"1차 목표 {fmt_price(tp1)}  ({(tp1 / p - 1) * 100:+.2f}%)  ← 절반 익절\n"
            f"2차 목표 {fmt_price(tp2)}  ({(tp2 / p - 1) * 100:+.2f}%)\n"
            f"권장 레버리지 최대 {lev}배 (손절 시 원금 손실 약 {risk * lev:.0f}%)")
    link = f"https://www.binance.com/ko/futures/{symbol}"
    return (f"{head}\n⏱ {cfg['interval']}봉 마감 기준\n\n"
            + "\n".join(f"• {x}" for x in reasons)
            + f"\n\n{plan}\n\n{link}")


# ───────────────────────── 실시간 감시 ─────────────────────────
def scan_symbol(symbol, cfg):
    kl = get_closed_klines(symbol, cfg["interval"])
    if len(kl) < 220:
        return symbol, None
    ind = Indicators(kl)
    return symbol, evaluate(ind, len(kl) - 1, cfg)


def run(cfg):
    syms, base_of = get_universe(cfg)
    universe_at = time.time()
    last_alert = {}
    log(f"감시 시작: {len(syms)}개 종목, {cfg['interval']}봉, 최소 점수 {cfg['min_score']}")
    tg_send(cfg, f"✅ 알리미 시작\n{len(syms)}개 종목 · {cfg['interval']}봉 · 최소 점수 {cfg['min_score']}")
    step = INTERVAL_MS[cfg["interval"]] / 1000
    cooldown = cfg["cooldown_minutes"] * 60

    while True:
        try:
            if time.time() - universe_at > 6 * 3600:  # 6시간마다 종목 목록 갱신
                syms, base_of = get_universe(cfg)
                universe_at = time.time()
                log(f"종목 목록 갱신: {len(syms)}개")

            t0 = time.time()
            alerts = 0
            with ThreadPoolExecutor(max_workers=cfg["max_workers"]) as ex:
                for sym, r in ex.map(lambda s: _safe_scan(s, cfg), syms):
                    if not r:
                        continue
                    for side in ("buy", "sell"):
                        if not cfg[f"alert_{side}"] or r[f"{side}_score"] < cfg["min_score"]:
                            continue
                        key = (sym, side)
                        if time.time() - last_alert.get(key, 0) < cooldown:
                            continue
                        last_alert[key] = time.time()
                        tg_send(cfg, build_message(sym, base_of.get(sym, sym), side, r, cfg))
                        alerts += 1
            log(f"스캔 완료: {len(syms)}개 / {time.time() - t0:.1f}초 / 알림 {alerts}건")
        except Exception as e:
            log(f"오류: {e} (60초 후 재시도)")
            time.sleep(60)
            continue

        # 다음 캔들 마감 직후(+5초)까지 대기
        now = time.time()
        wake = (now // step + 1) * step + 5
        time.sleep(max(5, wake - now))


def _safe_scan(sym, cfg):
    try:
        return scan_symbol(sym, cfg)
    except Exception as e:
        log(f"{sym} 실패: {e}")
        return sym, None


# ───────────────────────── 백테스트 ─────────────────────────
def backtest_series(kl, cfg, fee=0.001, max_hold=96, side="buy"):
    """신호 → 손절/목표가 중 먼저 닿는 쪽으로 청산. 같은 캔들에서 둘 다 닿으면 손절로 처리(보수적).
    side="buy"는 롱, side="sell"은 숏."""
    ind = Indicators(kl)
    trades = []
    i = 210
    n = len(kl)
    d = 1 if side == "buy" else -1
    while i < n - 1:
        r = evaluate(ind, i, cfg)
        if r and r[f"{side}_score"] >= cfg["min_score"]:
            entry = ind.c[i]
            sl = entry - d * cfg["atr_stop_mult"] * r["atr"]
            tp = entry + d * cfg["atr_target_mult"] * r["atr"]
            exit_p, j = None, i + 1
            while j < n and j <= i + max_hold:
                hit_sl = ind.l[j] <= sl if d == 1 else ind.h[j] >= sl
                hit_tp = ind.h[j] >= tp if d == 1 else ind.l[j] <= tp
                if hit_sl:
                    exit_p = sl
                    break
                if hit_tp:
                    exit_p = tp
                    break
                j += 1
            if exit_p is None:
                j = min(j, n - 1)
                exit_p = ind.c[j]
            trades.append(d * (exit_p / entry - 1) - 2 * fee)
            i = j + 1  # 포지션 청산 후 다음 신호
        else:
            i += 1
    return trades


def backtest(cfg, symbols):
    all_tr = []
    for sym in symbols:
        kl = get_closed_klines(sym.upper(), cfg["interval"], limit=1000)
        days = len(kl) * INTERVAL_MS[cfg["interval"]] / 86_400_000
        for side, label in (("buy", "롱"), ("sell", "숏")):
            tr = backtest_series(kl, cfg, side=side)
            all_tr += tr
            print(summary(f"{sym.upper()} {label}", tr, days))
    if len(symbols) > 1:
        print(summary("전체", all_tr, None))
    print("\n※ 과거 성과는 미래 수익을 보장하지 않습니다. 수수료 0.1%×2 반영, 슬리피지 미반영.")


def summary(name, tr, days):
    if not tr:
        return f"{name:<10} 신호 없음"
    win = sum(1 for x in tr if x > 0)
    total = 1.0
    for x in tr:
        total *= 1 + x
    period = f" / 약 {days:.0f}일" if days else ""
    return (f"{name:<10} 거래 {len(tr):>3}회{period} | 승률 {win / len(tr) * 100:5.1f}% | "
            f"평균 {sum(tr) / len(tr) * 100:+.2f}% | 누적 {(total - 1) * 100:+.1f}%")


# ───────────────────── 클라우드(GitHub Actions) 1회 실행 모드 ─────────────────────
STATE_PATH = os.path.join(HERE, "state.json")


def tg_find_chat_id(token):
    try:
        with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/getUpdates", timeout=15) as r:
            ups = json.loads(r.read().decode()).get("result", [])
        for u in reversed(ups):
            chat = (u.get("message") or {}).get("chat")
            if chat:
                return str(chat["id"])
    except Exception:
        pass
    return None


def run_action(cfg):
    """서버 없이 GitHub Actions가 15분마다 한 번씩 실행하는 모드."""
    # 미국 서버에서는 api.binance.com 이 막혀 있어 시세 전용 주소를 먼저 사용
    _good_base[0] = "https://data-api.binance.vision"
    state = {}
    if os.path.exists(STATE_PATH):
        try:
            with open(STATE_PATH, encoding="utf-8") as f:
                state = json.load(f)
        except Exception:
            state = {}

    if not cfg["telegram_bot_token"] or "여기에" in str(cfg["telegram_bot_token"]):
        sys.exit("TG_TOKEN 시크릿이 비어 있습니다. GitHub 저장소 Settings → Secrets 에 넣어주세요.")
    chat = str(cfg["telegram_chat_id"] or "")
    if not chat or "여기에" in chat:
        chat = state.get("chat_id") or tg_find_chat_id(cfg["telegram_bot_token"])
        if not chat:
            sys.exit("텔레그램 봇에게 아무 메시지나 먼저 보낸 뒤 다시 실행하세요.")
    cfg["telegram_chat_id"] = state["chat_id"] = chat

    syms, base_of = get_universe(cfg)
    if not state.get("started"):
        mode = "롱·숏 진입" if cfg.get("trade_mode") == "futures" else "매수·익절"
        tg_send(cfg, f"✅ 연결 완료!\n{len(syms)}개 종목을 {cfg['interval']}봉마다 감시하고\n{mode} 신호를 보내드려요.")
        state["started"] = True

    step = INTERVAL_MS[cfg["interval"]]
    now_ms = int(time.time() * 1000)
    sent = state.get("sent", {})          # "SYMBOL:side" -> 마지막 알림 시각(ms)
    seen = set(state.get("seen", []))     # 이미 확인한 "SYMBOL:side:캔들시각"
    cooldown_ms = cfg["cooldown_minutes"] * 60_000
    alerts = 0

    def work(sym):
        try:
            kl = get_closed_klines(sym, cfg["interval"])
            if len(kl) < 220:
                return sym, []
            ind = Indicators(kl)
            n = len(kl)
            # 실행이 지연되어 캔들을 건너뛰었을 수 있으니 최근 마감 2개를 확인
            return sym, [evaluate(ind, i, cfg) for i in (n - 2, n - 1)]
        except Exception as e:
            log(f"{sym} 실패: {e}")
            return sym, []

    with ThreadPoolExecutor(max_workers=cfg["max_workers"]) as ex:
        for sym, results in ex.map(work, syms):
            for r in results:
                if not r or now_ms - r["time"] > 3 * step:
                    continue
                for side in ("buy", "sell"):
                    if not cfg[f"alert_{side}"] or r[f"{side}_score"] < cfg["min_score"]:
                        continue
                    key = f"{sym}:{side}:{r['time']}"
                    if key in seen or now_ms - sent.get(f"{sym}:{side}", 0) < cooldown_ms:
                        continue
                    seen.add(key)
                    sent[f"{sym}:{side}"] = now_ms
                    tg_send(cfg, build_message(sym, base_of.get(sym, sym), side, r, cfg))
                    alerts += 1

    # 상태 저장 (오래된 기록 정리)
    state["sent"] = {k: v for k, v in sent.items() if now_ms - v < 2 * 86_400_000}
    state["seen"] = [k for k in seen if now_ms - int(k.rsplit(":", 1)[1]) < 86_400_000]
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f)
    log(f"스캔 완료: {len(syms)}개 종목, 알림 {alerts}건")


# ───────────────────────── 설정 마법사 ─────────────────────────
def is_configured(cfg):
    t, c = str(cfg["telegram_bot_token"]), str(cfg["telegram_chat_id"])
    return bool(t) and bool(c) and "여기에" not in t and "여기에" not in c


def save_config(cfg):
    keep = {k: cfg[k] for k in DEFAULT_CONFIG}
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(keep, f, ensure_ascii=False, indent=2)


def setup_wizard(cfg):
    print("\n==============================================")
    print("  바이낸스 시그널 알리미 - 처음 설정")
    print("==============================================\n")
    print("[1단계] 텔레그램에서 @BotFather 를 검색해 대화를 시작하세요.")
    print("        /newbot 입력 → 봇 이름 → 아이디(끝이 bot) 입력")
    print("        그러면 '123456789:ABC...' 모양의 토큰을 줍니다.\n")
    while True:
        token = input("토큰을 붙여넣고 Enter: ").strip()
        try:
            with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/getMe", timeout=15) as r:
                me = json.loads(r.read().decode())["result"]
            print(f"  ✔ 봇 확인: @{me['username']}\n")
            break
        except Exception:
            print("  ✘ 토큰이 맞지 않거나 인터넷 연결 문제입니다. 다시 입력해 주세요.\n")

    print(f"[2단계] 텔레그램에서 @{me['username']} 를 열고 [시작] 또는 아무 메시지나 보내세요.")
    print("        메시지를 기다리는 중... (최대 3분)")
    chat_id = None
    for _ in range(60):
        try:
            with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/getUpdates", timeout=15) as r:
                ups = json.loads(r.read().decode()).get("result", [])
            for u in reversed(ups):
                chat = (u.get("message") or {}).get("chat")
                if chat:
                    chat_id = chat["id"]
                    break
        except Exception:
            pass
        if chat_id:
            break
        time.sleep(3)
    if not chat_id:
        sys.exit("  ✘ 메시지를 받지 못했습니다. 봇에게 메시지를 보낸 뒤 다시 실행하세요.")
    print(f"  ✔ 연결됨 (chat_id {chat_id})\n")

    cfg["telegram_bot_token"], cfg["telegram_chat_id"] = token, str(chat_id)
    save_config(cfg)
    tg_send(cfg, "🔔 연결 완료! 이제 매수·매도 신호가 뜨면 여기로 알려드릴게요.")
    print("[완료] 휴대폰에 테스트 알림을 보냈습니다. 설정이 config.json에 저장되었어요.\n")


# ───────────────────────── main ─────────────────────────
def main():
    ap = argparse.ArgumentParser(description="바이낸스 전 종목 시그널 → 텔레그램 알림")
    ap.add_argument("--get-chat-id", action="store_true", help="텔레그램 chat_id 확인")
    ap.add_argument("--test-telegram", action="store_true", help="테스트 알림 전송")
    ap.add_argument("--backtest", nargs="+", metavar="SYMBOL", help="과거 성과 확인 (예: BTCUSDT ETHUSDT)")
    ap.add_argument("--once", action="store_true", help="한 번만 스캔하고 종료")
    ap.add_argument("--setup", action="store_true", help="텔레그램 설정 마법사 다시 실행")
    ap.add_argument("--action", action="store_true", help="GitHub Actions용 1회 실행")
    args = ap.parse_args()
    cfg = load_config()

    if args.action:
        return run_action(cfg)
    if args.setup or not is_configured(cfg):
        setup_wizard(cfg)
        if args.setup:
            return

    if args.get_chat_id:
        return tg_get_chat_id(cfg)
    if args.test_telegram:
        ok = tg_send(cfg, "🔔 테스트 알림입니다. 이 메시지가 보이면 설정 완료!")
        print("전송 성공" if ok else "전송 실패 — 토큰과 chat_id를 확인하세요.")
        return
    if args.backtest:
        return backtest(cfg, args.backtest)
    if args.once:
        syms, base_of = get_universe(cfg)
        log(f"{len(syms)}개 종목 1회 스캔")
        with ThreadPoolExecutor(max_workers=cfg["max_workers"]) as ex:
            for sym, r in ex.map(lambda s: _safe_scan(s, cfg), syms):
                for side in ("buy", "sell"):
                    if r and cfg[f"alert_{side}"] and r[f"{side}_score"] >= cfg["min_score"]:
                        tg_send(cfg, build_message(sym, base_of.get(sym, sym), side, r, cfg))
        return
    try:
        run(cfg)
    except KeyboardInterrupt:
        log("종료합니다.")


if __name__ == "__main__":
    main()
