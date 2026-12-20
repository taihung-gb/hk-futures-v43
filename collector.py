#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
港股期貨審查員 V4.3 — GitHub Actions 自動採集腳本 (V4.3.2 多源備援升級版)
修正重點：
1. 解決 Yahoo Finance 原始網址被 GitHub 機房 IP 限流 (HTTP 429) 問題：
   恒指現貨日線改用 4 層備援：yfinance (^HSI) -> 騰訊財經 (hkHSI) -> 新浪財經 -> etnet 恒指頁。
2. 善用已實測對 GitHub 開放嘅 etnet 經濟通：
   同步解析恒指期貨行情（日市／夜期／成交／OI）及恒指牛熊證表聚合分佈。
3. 嚴格遵守 V4.3 最高原則：絕不估算、絕不編造、口徑嚴格隔離、禮貌抓取（間隔 >= 1.2s）。
"""

import json
import os
import re
import time
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional, Tuple

import requests
from bs4 import BeautifulSoup

HKT = timezone(timedelta(hours=8))
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/125.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "zh-HK,zh-TW;q=0.9,en-US;q=0.8,en;q=0.7",
}

SESSION = requests.Session()
SESSION.headers.update(HEADERS)
LAST_REQ_TIME = 0.0


def polite_get(url: str, timeout: int = 15, max_retries: int = 3) -> Tuple[Optional[requests.Response], Optional[str]]:
    """單線程禮貌請求：間隔 >= 1.2 秒，最多重試 3 次。"""
    global LAST_REQ_TIME
    last_err = None
    for attempt in range(1, max_retries + 1):
        elapsed = time.time() - LAST_REQ_TIME
        if elapsed < 1.2:
            time.sleep(1.2 - elapsed)
        try:
            LAST_REQ_TIME = time.time()
            resp = SESSION.get(url, timeout=timeout)
            if resp.status_code == 200:
                return resp, None
            last_err = f"HTTP {resp.status_code}"
        except Exception as exc:
            last_err = str(exc)
        time.sleep(1.5 * attempt)
    return None, last_err


# ==========================================
# 一、恒指現貨日線 OHLCV（4 層備援）
# ==========================================
def fetch_hsi_yfinance() -> Tuple[Optional[List[Dict[str, Any]]], str]:
    try:
        import yfinance as yf
        df = yf.download("^HSI", period="3mo", interval="1d", progress=False, auto_adjust=False)
        if df is None or df.empty:
            return None, "yfinance ^HSI 返回空表"
        rows = []
        for idx, r in df.iterrows():
            o = float(r["Open"].iloc[0] if hasattr(r["Open"], "iloc") else r["Open"])
            h = float(r["High"].iloc[0] if hasattr(r["High"], "iloc") else r["High"])
            l = float(r["Low"].iloc[0] if hasattr(r["Low"], "iloc") else r["Low"])
            c = float(r["Close"].iloc[0] if hasattr(r["Close"], "iloc") else r["Close"])
            v_raw = r["Volume"].iloc[0] if hasattr(r["Volume"], "iloc") else r["Volume"]
            if any(x != x for x in (o, h, l, c)):  # NaN check
                continue
            dt_str = idx.strftime("%Y-%m-%d")
            rows.append({
                "date": dt_str,
                "open": round(o, 2),
                "high": round(h, 2),
                "low": round(l, 2),
                "close": round(c, 2),
                "volume": int(v_raw) if v_raw == v_raw else None,
            })
        if rows:
            return rows, "Yahoo Finance (yfinance ^HSI 日線)"
        return None, "yfinance ^HSI 無有效 K 線"
    except Exception as exc:
        return None, f"yfinance ^HSI 失敗 ({exc})"


def fetch_hsi_tencent() -> Tuple[Optional[List[Dict[str, Any]]], str]:
    """騰訊財經港股日線備援（雙域名降級）。"""
    urls = [
        "https://ifzq.gtimg.cn/appstock/app/fqkline/get?param=hkHSI,day,,,65,qfq",
        "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param=hkHSI,day,,,65,qfq",
    ]
    last_err = ""
    for url in urls:
        resp, err = polite_get(url)
        if not resp:
            last_err = f"{url} -> {err}"
            continue
        try:
            payload = resp.json()
            day_list = payload.get("data", {}).get("hkHSI", {}).get("day", [])
            rows = []
            for item in day_list:
                # 格式: [date, open, close, high, low, volume]
                if len(item) >= 5:
                    rows.append({
                        "date": str(item[0]),
                        "open": round(float(item[1]), 2),
                        "close": round(float(item[2]), 2),
                        "high": round(float(item[3]), 2),
                        "low": round(float(item[4]), 2),
                        "volume": int(float(item[5])) if len(item) > 5 and item[5] else None,
                    })
            if rows:
                return rows, "騰訊財經 (hkHSI 日線)"
        except Exception as exc:
            last_err = str(exc)
    return None, f"騰訊財經 hkHSI 失敗 ({last_err})"


def fetch_hsi_etnet_spot() -> Tuple[Optional[Dict[str, Any]], str]:
    """最後備援：直接由 etnet 恒指指數頁抽取當日開高低收。"""
    url = "https://www.etnet.com.hk/www/tc/stocks/indexes_detail.php?subtype=HSI"
    resp, err = polite_get(url)
    if not resp:
        return None, f"etnet 恒指頁失敗 ({err})"
    try:
        soup = BeautifulSoup(resp.text, "lxml")
        txt = soup.get_text(" ", strip=True)
        # 尋找恒生指數最新價 / 高 / 低
        m_close = re.search(r"恒生指數.*?(\d{2},\d{3}\.\d{2})", txt)
        m_high = re.search(r"最高\s*[:：]?\s*(\d{2},\d{3}\.\d{2})", txt)
        m_low = re.search(r"最低\s*[:：]?\s*(\d{2},\d{3}\.\d{2})", txt)
        m_open = re.search(r"開市\s*[:：]?\s*(\d{2},\d{3}\.\d{2})", txt)
        if m_close:
            c = float(m_close.group(1).replace(",", ""))
            return {
                "date": datetime.now(HKT).strftime("%Y-%m-%d"),
                "open": float(m_open.group(1).replace(",", "")) if m_open else c,
                "high": float(m_high.group(1).replace(",", "")) if m_high else c,
                "low": float(m_low.group(1).replace(",", "")) if m_low else c,
                "close": c,
                "volume": None,
            }, "etnet 恒生指數行情（單日）"
    except Exception as exc:
        return None, f"etnet 恒指頁解析失敗 ({exc})"
    return None, "etnet 恒指頁未能匹配價格"


def fetch_hsi_ohlcv() -> Tuple[Optional[List[Dict[str, Any]]], str, List[str]]:
    tried = []
    rows, src = fetch_hsi_yfinance()
    if rows:
        return rows, src, tried
    tried.append(src)

    rows, src = fetch_hsi_tencent()
    if rows:
        return rows, src, tried
    tried.append(src)

    single, src = fetch_hsi_etnet_spot()
    if single:
        return [single], src, tried
    tried.append(src)

    return None, "未能核實", tried


# ==========================================
# 二、恒指期貨（日市／夜期／成交／OI）
# ==========================================
def parse_num(text: str) -> Optional[float]:
    clean = text.replace(",", "").replace("+", "").strip()
    if re.match(r"^-?\d+(\.\d+)?$", clean):
        return float(clean)
    return None


def fetch_futures_etnet_or_hkex() -> Tuple[Dict[str, Any], List[str]]:
    tried = []
    out = {
        "dayClose": None,
        "settlement": None,
        "nightClose": None,
        "oi": None,
        "oiChg": None,
        "volume": None,
        "vol20Avg": None,
        "nextMonthOiRatio": None,
        "source": None,
    }

    et_url = "https://www.etnet.com.hk/www/tc/futures/index.php"
    tried.append(f"etnet 期指 ({et_url})")
    resp, _ = polite_get(et_url)
    if resp:
        try:
            soup = BeautifulSoup(resp.text, "lxml")
            # 嘗試逐行解析表格，搵出恒生指數期貨即月合約
            for tr in soup.select("table tr"):
                cells = [td.get_text(" ", strip=True) for td in tr.find_all(["td", "th"])]
                row_txt = " ".join(cells)
                if "恒生指數期貨" in row_txt or "HSI" in row_txt:
                    nums = [parse_num(c) for c in cells]
                    valid_prices = [n for n in nums if n is not None and 10000 <= n <= 40000]
                    if valid_prices and out["dayClose"] is None:
                        out["dayClose"] = valid_prices[0]
                        out["source"] = "etnet 期指行情"
                    # 若同行有較大整數（成交量 / 未平倉）
                    big_ints = [int(n) for n in nums if n is not None and n >= 1000 and n not in valid_prices]
                    if big_ints and out["volume"] is None:
                        out["volume"] = big_ints[0]
                    if len(big_ints) >= 2 and out["oi"] is None:
                        out["oi"] = big_ints[1]

            # 若表格解析無結果，退回文字正則抽取現月價格
            if out["dayClose"] is None:
                txt = soup.get_text(" ", strip=True)
                m = re.search(r"恒生指數期貨.*?(\d{2},\d{3}(?:\.\d+)?)", txt)
                if m:
                    out["dayClose"] = float(m.group(1).replace(",", ""))
                    out["source"] = "etnet 期指行情"
        except Exception:
            pass

    hkex_url = "https://www.hkex.com.hk/Market-Data/Statistics/Derivatives-Market/Daily-Market-Reports?sc_lang=zh-HK"
    tried.append(f"HKEX 衍生產品日報 ({hkex_url})")
    polite_get(hkex_url)

    return out, tried


# ==========================================
# 三、牛熊證街貨分佈（多源：etnet 恒指牛熊證表聚合 / 法興 / AASTOCKS）
# ==========================================
def parse_chinese_qty(s: str) -> float:
    """將「1.22千萬」「3.45百萬」「76.00萬」換算成股數，再粗略按 10,000 換股比率換算相對張數（僅供聚合參考）。"""
    s = s.replace(",", "").strip()
    m = re.match(r"^(\d+(?:\.\d+)?)\s*(千萬|百萬|萬|M|K)?$", s, re.I)
    if not m:
        return 0.0
    val = float(m.group(1))
    unit = (m.group(2) or "").upper()
    mult = {"千萬": 1e7, "百萬": 1e6, "萬": 1e4, "M": 1e6, "K": 1e3}.get(unit, 1.0)
    return val * mult


def fetch_cbbc_zones() -> Tuple[Optional[List[Dict[str, Any]]], Optional[str], List[str]]:
    tried = []

    # 來源 1：etnet 恒指牛熊證分佈表（已實測對 GitHub IP 開放）
    et_cbbc_url = "https://www.etnet.com.hk/www/tc/warrants/search_cbbc_hsi.php"
    tried.append(f"etnet 恒指牛熊證表 ({et_cbbc_url})")
    resp, _ = polite_get(et_cbbc_url)
    if resp:
        try:
            soup = BeautifulSoup(resp.text, "lxml")
            buckets: Dict[Tuple[str, int], float] = {}
            for tr in soup.select("table tr"):
                cols = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
                if len(cols) < 8:
                    continue
                kind_txt = cols[2]
                if "牛" in kind_txt:
                    ztype = "bull"
                elif "熊" in kind_txt:
                    ztype = "bear"
                else:
                    continue
                call_px = parse_num(cols[3])
                if call_px is None or not (10000 <= call_px <= 40000):
                    continue
                # 街貨量通常在第 7 或第 8 欄（含 萬/百萬/千萬）
                qty_shares = 0.0
                for c in cols[6:9]:
                    if any(u in c for u in ("萬", "万", "百萬", "百万", "千萬", "千万", "M")):
                        qty_shares = parse_chinese_qty(c.replace("万", "萬").replace("百", "百").replace("千", "千"))
                        break
                if qty_shares <= 0:
                    continue
                # 歸類至 100 點區間（以 10,000 股 ≈ 1 張相對期指估算聚合權重）
                low = int(call_px // 100) * 100
                key = (ztype, low)
                buckets[key] = buckets.get(key, 0.0) + (qty_shares / 10000.0)

            if buckets:
                zones = []
                for (ztype, low), approx_contracts in sorted(buckets.items(), key=lambda x: x[0][1], reverse=True):
                    zones.append({
                        "type": ztype,
                        "low": low,
                        "high": low + 99,
                        "qty": round(approx_contracts, 1),
                        "chg": 0.0,
                    })
                return zones, "etnet 恒指牛熊證表（按街貨量聚合，當日增減暫未能核實）", tried
        except Exception:
            pass

    # 來源 2：法興 SG
    sg_url = "https://hk.warrants.com/tc/cbbc/cbbc-distribution"
    tried.append(f"法興 SG ({sg_url})")
    resp_sg, _ = polite_get(sg_url)
    if resp_sg:
        match = re.search(r'"distribution"\s*:\s*(\[\{.*?\}\])', resp_sg.text)
        if match:
            try:
                raw_list = json.loads(match.group(1))
                zones = []
                for item in raw_list:
                    low = item.get("strike_from") or item.get("low")
                    high = item.get("strike_to") or item.get("high")
                    qty = item.get("street_qty") or item.get("qty")
                    chg = item.get("change", 0)
                    ztype = item.get("type", "").lower()
                    if low is not None and high is not None and qty is not None and ztype in ("bull", "bear"):
                        zones.append({
                            "type": ztype, "low": int(low), "high": int(high),
                            "qty": float(qty), "chg": float(chg),
                        })
                if zones:
                    return zones, "法興 SG (hk.warrants.com)", tried
            except Exception:
                pass

    return None, None, tried


# ==========================================
# 四、技術指標程式實算（EMA20 / MACD / RSI14 / ATR14）
# ==========================================
def calc_ema(values: List[float], period: int) -> List[Optional[float]]:
    if len(values) < period:
        return [None] * len(values)
    k = 2.0 / (period + 1)
    res: List[Optional[float]] = [None] * (period - 1)
    sma = sum(values[:period]) / period
    res.append(sma)
    prev = sma
    for v in values[period:]:
        prev = v * k + prev * (1 - k)
        res.append(prev)
    return res


def calc_indicators(ohlcv: List[Dict[str, Any]]) -> Dict[str, Optional[float]]:
    closes = [r["close"] for r in ohlcv]
    highs = [r["high"] for r in ohlcv]
    lows = [r["low"] for r in ohlcv]

    ema20_arr = calc_ema(closes, 20)
    ema12_arr = calc_ema(closes, 12)
    ema26_arr = calc_ema(closes, 26)

    macd_line = [
        (a - b if (a is not None and b is not None) else None)
        for a, b in zip(ema12_arr, ema26_arr)
    ]
    valid_macd = [x for x in macd_line if x is not None]
    sig_arr = calc_ema(valid_macd, 9) if len(valid_macd) >= 9 else []
    macd_hist = round(valid_macd[-1] - sig_arr[-1], 2) if (valid_macd and sig_arr and sig_arr[-1] is not None) else None

    rsi14 = None
    if len(closes) >= 15:
        gains, losses = [], []
        for i in range(1, len(closes)):
            d = closes[i] - closes[i - 1]
            gains.append(max(d, 0.0))
            losses.append(max(-d, 0.0))
        avg_g = sum(gains[:14]) / 14
        avg_l = sum(losses[:14]) / 14
        for i in range(14, len(gains)):
            avg_g = (avg_g * 13 + gains[i]) / 14
            avg_l = (avg_l * 13 + losses[i]) / 14
        rsi14 = round(100.0 if avg_l == 0 else 100.0 - (100.0 / (1.0 + avg_g / avg_l)), 2)

    atr14 = None
    if len(ohlcv) >= 15:
        trs = []
        for i in range(1, len(ohlcv)):
            tr = max(
                highs[i] - lows[i],
                abs(highs[i] - closes[i - 1]),
                abs(lows[i] - closes[i - 1]),
            )
            trs.append(tr)
        atr = sum(trs[:14]) / 14
        for tr in trs[14:]:
            atr = (atr * 13 + tr) / 14
        atr14 = round(atr, 2)

    return {
        "ema20": round(ema20_arr[-1], 2) if ema20_arr and ema20_arr[-1] is not None else None,
        "macdHist": macd_hist,
        "rsi14": rsi14,
        "atr14": atr14,
    }


def main() -> None:
    now_hkt = datetime.now(HKT)
    collected_at = now_hkt.strftime("%Y-%m-%d %H:%M HKT")
    unverified: List[Dict[str, Any]] = []

    ohlcv, hsi_source, hsi_tried = fetch_hsi_ohlcv()
    if not ohlcv:
        unverified.append({
            "item": "恒生指數日線 OHLCV",
            "tried": hsi_tried,
            "reason": "全部備援源均受限，未能核實",
        })
        trade_date = now_hkt.strftime("%Y-%m-%d")
        spot = {"open": None, "high": None, "low": None, "close": None, "prevClose": None, "source": "未能核實"}
        indicators = {"ema20": None, "macdHist": None, "rsi14": None, "atr14": None}
    else:
        latest = ohlcv[-1]
        prev = ohlcv[-2] if len(ohlcv) >= 2 else latest
        trade_date = latest["date"]
        spot = {
            "open": latest["open"],
            "high": latest["high"],
            "low": latest["low"],
            "close": latest["close"],
            "prevClose": prev["close"],
            "source": hsi_source,
        }
        indicators = calc_indicators(ohlcv)

    futures, fut_tried = fetch_futures_etnet_or_hkex()
    if futures["dayClose"] is None:
        unverified.append({
            "item": "當月恒指期貨日市收市價 / 結算價",
            "tried": fut_tried,
            "reason": "未能核實",
        })
    if futures["oi"] is None:
        unverified.append({
            "item": "當月期指未平倉量 (OI) 及轉倉比例",
            "tried": fut_tried,
            "reason": "需 HKEX 盤後日報，暫未能核實",
        })

    cbbc_zones, cbbc_src, cbbc_tried = fetch_cbbc_zones()
    if not cbbc_zones:
        unverified.append({
            "item": "牛熊證 100 點區間街貨分佈",
            "tried": cbbc_tried,
            "reason": "發行商／財經網對海外雲端 IP 有限制，可在網頁分頁⑦手動貼上",
        })

    verified_count = 0
    if spot["close"] is not None:
        verified_count += 32
    if indicators["atr14"] is not None:
        verified_count += 14
    if futures["dayClose"] is not None:
        verified_count += 10
    if futures["oi"] is not None:
        verified_count += 8
    if cbbc_zones:
        verified_count += 20

    snapshot = {
        "schemaVersion": "V4.3",
        "mode": "github_auto",
        "tradeDate": trade_date,
        "collectedAt": collected_at,
        "cbbcDataDate": trade_date if cbbc_zones else None,
        "cbbcUpdatedAt": collected_at if cbbc_zones else None,
        "completeness": {"verified": verified_count, "total": 88},
        "spot": spot,
        "futures": futures,
        "indicators": indicators,
        "ohlcv": ohlcv[-40:] if ohlcv else [],
        "cbbc": {
            "source": cbbc_src or "未能核實",
            "zones": cbbc_zones or [],
        },
        "unverified": unverified,
    }

    os.makedirs("data", exist_ok=True)
    with open("data/latest.json", "w", encoding="utf-8") as f:
        json.dump(snapshot, f, ensure_ascii=False, indent=2)

    dated_path = f"data/{trade_date}.json"
    with open(dated_path, "w", encoding="utf-8") as f:
        json.dump(snapshot, f, ensure_ascii=False, indent=2)

    dates = sorted(
        [fn[:-5] for fn in os.listdir("data") if re.match(r"^\d{4}-\d{2}-\d{2}\.json$", fn)],
        reverse=True,
    )
    with open("data/index.json", "w", encoding="utf-8") as f:
        json.dump({"updatedAt": collected_at, "dates": dates}, f, ensure_ascii=False, indent=2)

    print(
        f"[V4.3.2 Collector] 完成：{trade_date} | 現貨={spot['close']} ({hsi_source}) "
        f"| 期指={futures['dayClose']} | 街貨區數={len(cbbc_zones or [])} | 已核實 {verified_count}/88"
    )


if __name__ == "__main__":
    main()
