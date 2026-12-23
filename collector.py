#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
港股期貨審查員 V4.7 — GitHub Actions 嚴格口徑審計採集腳本
V4.7 定版核心修正（針對獨立審查挑錯）：
1. 南向資金改以 HKEX 官方當日 Stock Connect 統計 (data_tab_daily_YYYYMMDDe.js，港元口徑) 為首選，
   直接以「買入成交額 − 賣出成交額」計算當日滬＋深港股通淨流入（億港元）。
2. 強制「防舊扮新」日期核對閘門：
   - 南向資金日期 != 交易日 (tradeDate)：嚴格禁止代入資金評分，totalNetBil 強制設為 None，扣 6 分。
   - HKEX 期指日報日期 != 交易日 (tradeDate)：保留歷史均量／基差基線，當日結算/OI/增減/成交/下月佔比設為 None，扣分並留痕。
   - BOCI/UBS 牛熊街貨日期 != 交易日 (tradeDate)：標記 isStale=True 並寫入「未能核實清單」，不給滿分。
   - yfinance prevClose 與本地存檔前一日 close 偏差 > 5 點：寫入 prevCloseRef/prevCloseDiff 並留痕警示。
3. 保留 V4.5 已驗證成功嘅 BOCI/UBS 對沖期指張數（Playwright）及 HKEX 20 日均量回補。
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
    """單線程禮貌請求：間隔 >= 1.1 秒，最多重試 3 次。"""
    global LAST_REQ_TIME
    last_err = None
    for attempt in range(1, max_retries + 1):
        elapsed = time.time() - LAST_REQ_TIME
        if elapsed < 1.1:
            time.sleep(1.1 - elapsed)
        try:
            LAST_REQ_TIME = time.time()
            resp = SESSION.get(url, timeout=timeout)
            if resp.status_code == 200:
                return resp, None
            last_err = f"HTTP {resp.status_code}"
            if resp.status_code == 404:
                return None, "HTTP 404"
        except Exception as exc:
            last_err = str(exc)
        time.sleep(1.2 * attempt)
    return None, last_err


def parse_num(text: str) -> Optional[float]:
    clean = str(text).replace(",", "").replace("+", "").strip()
    if re.match(r"^-?\d+(\.\d+)?$", clean):
        return float(clean)
    return None


def fetch_rendered_text_playwright(url: str, click_selectors: Optional[List[str]] = None, wait_ms: int = 4500) -> Tuple[Optional[str], Optional[str]]:
    """使用 Playwright 無頭瀏覽器渲染動態網頁（僅於靜態請求抓唔到數據時調用）。"""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return None, "未安裝 playwright"

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(
                user_agent=HEADERS["User-Agent"],
                locale="zh-HK",
                timezone_id="Asia/Hong_Kong",
                viewport={"width": 1366, "height": 900},
            )
            page = context.new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(2000)

            if click_selectors:
                for sel in click_selectors:
                    try:
                        loc = page.locator(sel).first
                        if loc.is_visible(timeout=1500):
                            loc.click(timeout=2000)
                            page.wait_for_timeout(1500)
                            break
                    except Exception:
                        continue

            page.wait_for_timeout(wait_ms)
            body_text = page.inner_text("body")
            browser.close()
            return body_text, None
    except Exception as exc:
        return None, str(exc)


# ==========================================
# 一、恒指現貨日線 OHLCV（多層備援）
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
            if any(x != x for x in (o, h, l, c)):
                continue
            rows.append({
                "date": idx.strftime("%Y-%m-%d"),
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
    url = "https://www.etnet.com.hk/www/tc/stocks/indexes_detail.php?subtype=HSI"
    resp, err = polite_get(url)
    if not resp:
        return None, f"etnet 恒指頁失敗 ({err})"
    try:
        soup = BeautifulSoup(resp.text, "lxml")
        txt = soup.get_text(" ", strip=True)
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
# 二、恒指期貨：HKEX 官方日報 + 20 日均量自動回補 + etnet 實時
# ==========================================
def parse_hkex_hsif_report(text: str) -> Optional[Dict[str, Any]]:
    contracts = []
    row_pattern = re.compile(
        r"\b([A-Z]{3}-\d{2})\s+"
        r"([\d,]+)\s+([\d,]+)\s+([\d,]+)\s+([\d,]+)\s+([\d,]+)\s*\|\s*"
        r"([\d,]+)\s+([\d,]+)\s+([\d,]+)\s+([\d,]+)\s+([\d,]+)\s+([+-]?[\d,]+)\s*\|\s*"
        r"([\d,]+)\s+([\d,]+)\s+([\d,]+)\s+([\d,]+)\s+([+-]?[\d,]+)"
    )
    for m in row_pattern.finditer(text):
        contracts.append({
            "month": m.group(1),
            "t1Close": parse_num(m.group(5)),
            "t1Vol": int(parse_num(m.group(6)) or 0),
            "dayVol": int(parse_num(m.group(10)) or 0),
            "settlement": parse_num(m.group(11)),
            "settleChg": parse_num(m.group(12)),
            "combinedVol": int(parse_num(m.group(15)) or 0),
            "oi": int(parse_num(m.group(16)) or 0),
            "oiChg": int(parse_num(m.group(17)) or 0),
        })

    if not contracts:
        return None

    front = contracts[0]
    nxt = contracts[1] if len(contracts) >= 2 else None
    total_oi = sum(c["oi"] for c in contracts)
    next_ratio = None
    if nxt and (front["oi"] + nxt["oi"]) > 0:
        next_ratio = round(nxt["oi"] / (front["oi"] + nxt["oi"]) * 100.0, 1)

    return {
        "frontMonth": front["month"],
        "settlement": front["settlement"],
        "t1Close": front["t1Close"] if front["t1Close"] and front["t1Close"] > 0 else None,
        "dayVolume": front["dayVol"],
        "combinedVolume": front["combinedVol"],
        "oi": front["oi"],
        "oiChg": front["oiChg"],
        "totalOi": total_oi,
        "nextMonth": nxt["month"] if nxt else None,
        "nextMonthOi": nxt["oi"] if nxt else None,
        "nextMonthOiRatio": next_ratio,
    }


def backfill_hkex_history(trade_date: str, spot_by_date: Dict[str, float]) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]], List[str]]:
    os.makedirs("data", exist_ok=True)
    cache_path = "data/hsif_vol_history.json"
    cache = {"records": {}, "missing": []}
    if os.path.exists(cache_path):
        try:
            with open(cache_path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, dict) and "records" in loaded:
                    cache = loaded
        except Exception:
            pass

    records: Dict[str, Any] = cache.get("records", {})
    missing: set = set(cache.get("missing", []))
    tried: List[str] = []

    try:
        base_dt = datetime.strptime(trade_date, "%Y-%m-%d")
    except Exception:
        base_dt = datetime.now(HKT).replace(tzinfo=None)

    fetched_new = 0
    for delta in range(0, 38):
        dt = base_dt - timedelta(days=delta)
        if dt.weekday() >= 5:
            continue
        d_str = dt.strftime("%Y-%m-%d")

        valid_dates = sorted([k for k in records.keys() if k <= trade_date], reverse=True)
        if len(valid_dates) >= 20 and delta >= 2:
            break

        if d_str in records:
            continue
        if d_str in missing and delta >= 2:
            continue

        yymmdd = dt.strftime("%y%m%d")
        hkex_url = f"https://www.hkex.com.hk/eng/stat/dmstat/dayrpt/hsif{yymmdd}.htm"
        tried.append(f"HKEX 日報 ({hkex_url})")
        resp_hk, err = polite_get(hkex_url, max_retries=2)
        fetched_new += 1
        if resp_hk and "HANG SENG INDEX FUTURES" in resp_hk.text.upper():
            parsed = parse_hkex_hsif_report(resp_hk.text)
            if parsed:
                records[d_str] = parsed
                missing.discard(d_str)
            else:
                missing.add(d_str)
        elif err == "HTTP 404" and delta >= 2:
            missing.add(d_str)

        if fetched_new >= 25:
            break

    sorted_keys = sorted(records.keys(), reverse=True)[:40]
    trimmed_records = {k: records[k] for k in sorted_keys}
    with open(cache_path, "w", encoding="utf-8") as f:
        json.dump({"records": trimmed_records, "missing": sorted(list(missing))[-30:]}, f, ensure_ascii=False, indent=2)

    valid_dates = [k for k in sorted_keys if k <= trade_date]
    latest_date = valid_dates[0] if valid_dates else None
    latest_rec = trimmed_records[latest_date] if latest_date else None

    vols = [trimmed_records[d]["combinedVolume"] for d in valid_dates[:20] if trimmed_records[d].get("combinedVolume")]
    vol20_avg = round(sum(vols) / len(vols)) if len(vols) >= 5 else None

    bases = []
    for d in valid_dates[:20]:
        settl = trimmed_records[d].get("settlement")
        sp = spot_by_date.get(d)
        if settl is not None and sp is not None:
            bases.append(settl - sp)

    stats = {
        "latestDate": latest_date,
        "vol20Avg": vol20_avg,
        "volSampleDays": len(vols),
        "avgBasis5d": round(sum(bases[:5]) / len(bases[:5]), 2) if len(bases) >= 3 else None,
        "avgBasis20d": round(sum(bases[:20]) / len(bases[:20]), 2) if len(bases) >= 10 else None,
    }
    return stats, latest_rec, tried[:5]


def fetch_futures_combined(trade_date: str, spot_by_date: Dict[str, float]) -> Tuple[Dict[str, Any], List[str]]:
    tried = []
    out = {
        "dayClose": None,
        "settlement": None,
        "nightClose": None,
        "oi": None,
        "oiChg": None,
        "noi": None,
        "volume": None,
        "vol20Avg": None,
        "volSampleDays": 0,
        "avgBasis5d": None,
        "avgBasis20d": None,
        "nextMonthOiRatio": None,
        "frontMonth": None,
        "hkexReportDate": None,
        "hkexIsStale": False,
        "source": None,
    }
    sources_used = []

    et_url = "https://www.etnet.com.hk/www/tc/futures/index.php"
    tried.append(f"etnet 期指 ({et_url})")
    resp, _ = polite_get(et_url)
    if resp:
        try:
            soup = BeautifulSoup(resp.text, "lxml")
            txt = soup.get_text(" ", strip=True)

            m_day = re.search(r"恒生指數期貨\(\d{2}/\d{4}\)\s*日市\s*([\d,]+(?:\.\d+)?)", txt)
            if m_day:
                out["dayClose"] = parse_num(m_day.group(1))
                sources_used.append("etnet期指(日市)")

            m_day_vol = re.search(r"恒生指數期貨\(\d{2}/\d{4}\)\s*日市.*?成交張數\s*[:：]\s*([\d,]+)", txt)
            if m_day_vol:
                out["volume"] = int(parse_num(m_day_vol.group(1)) or 0)

            m_night = re.search(r"恒生指數期貨\(\d{2}/\d{4}\)\s*夜市\s*([\d,]+(?:\.\d+)?)", txt)
            if not m_night:
                m_night = re.search(r"期指\(夜\)\s*(?:高水|低水|平水)?\s*\d*\s*([\d,]+(?:\.\d+)?)", txt)
            if m_night:
                val = parse_num(m_night.group(1))
                if val and 10000 <= val <= 40000:
                    out["nightClose"] = val
                    sources_used.append("etnet期指(夜市)")

            m_goi = re.search(r"未平倉總數\(GOI\)\s*[:：︰]\s*([\d,]+)", txt)
            if m_goi:
                out["oi"] = int(parse_num(m_goi.group(1)) or 0)
            m_noi = re.search(r"未平倉淨數\(NOI\)\s*[:：︰]\s*([\d,]+)", txt)
            if m_noi:
                out["noi"] = int(parse_num(m_noi.group(1)) or 0)
        except Exception:
            pass

    hk_stats, latest_rec, hk_tried = backfill_hkex_history(trade_date, spot_by_date)
    tried.extend(hk_tried)
    if latest_rec:
        is_hkex_fresh = (hk_stats["latestDate"] == trade_date)
        out["hkexReportDate"] = hk_stats["latestDate"]
        out["hkexIsStale"] = not is_hkex_fresh
        out["vol20Avg"] = hk_stats["vol20Avg"]
        out["volSampleDays"] = hk_stats["volSampleDays"]
        out["avgBasis5d"] = hk_stats["avgBasis5d"]
        out["avgBasis20d"] = hk_stats["avgBasis20d"]
        if is_hkex_fresh:
            out["frontMonth"] = latest_rec["frontMonth"]
            out["settlement"] = latest_rec["settlement"]
            out["oi"] = latest_rec["oi"]
            out["oiChg"] = latest_rec["oiChg"]
            out["nextMonthOiRatio"] = latest_rec["nextMonthOiRatio"]
            if latest_rec["combinedVolume"]:
                out["volume"] = latest_rec["combinedVolume"]
            if out["nightClose"] is None and latest_rec["t1Close"]:
                out["nightClose"] = latest_rec["t1Close"]
            sources_used.append(f"HKEX官方日報({hk_stats['latestDate']}，回補{hk_stats['volSampleDays']}日)")
        else:
            # 防舊扮新：HKEX 日報尚未更新至 trade_date，當日結算/OI/增減/成交不套用舊值
            out["oi"] = None
            out["oiChg"] = None
            out["settlement"] = None
            out["nextMonthOiRatio"] = None
            out["volume"] = None
            sources_used.append(f"HKEX歷史基線(最新僅至{hk_stats['latestDate']}，未出{trade_date}日報)")

    out["source"] = " + ".join(dict.fromkeys(sources_used)) if sources_used else "未能核實"
    return out, tried


# ==========================================
# 三、牛熊證街貨分佈（BOCI 中銀國際 -> UBS 瑞銀 -> etnet 備援）
# ==========================================
def parse_boci_cbbc_text(text: str, spot_ref: Optional[float] = None) -> Tuple[List[Dict[str, Any]], Optional[str], Optional[str]]:
    updated_at = None
    data_date = None
    m_upd = re.search(r"最後更新時間\s*[:：]\s*(\d{2})/(\d{2})/(\d{4})\s+(\d{2}:\d{2})", text)
    if m_upd:
        updated_at = f"{m_upd.group(3)}-{m_upd.group(2)}-{m_upd.group(1)} {m_upd.group(4)} HKT"
    m_rec = re.search(r"以往記錄\s+(\d{4}-\d{2}-\d{2})", text)
    if m_rec:
        data_date = m_rec.group(1)
    elif updated_at:
        data_date = updated_at[:10]

    m_spot = re.search(r"上日收市價\s*[:：]\s*([\d,]+\.\d+)", text)
    ref_price = parse_num(m_spot.group(1)) if m_spot else spot_ref

    split_pos = text.find("上日收市價")
    pattern = re.compile(
        r"(\d{2},\d{3})\s*-\s*(\d{2},\d{3})"
        r".*?街貨相對期指張數\(張\)\s*[:：]\s*([\d,]+(?:\.\d+)?)"
        r"\s+[\d,]+\(([+-]?[\d,]+)\)",
        re.S,
    )

    zones = []
    seen = set()
    for m in pattern.finditer(text):
        low = int(m.group(1).replace(",", ""))
        high = int(m.group(2).replace(",", ""))
        qty = round(float(m.group(3).replace(",", "")), 1)
        chg = float(m.group(4).replace(",", ""))
        if not (10000 <= low <= 40000) or (high - low) not in (49, 99, 199, 299, 499):
            continue
        if split_pos != -1:
            ztype = "bear" if m.start() < split_pos else "bull"
        elif ref_price is not None:
            ztype = "bear" if low >= ref_price else "bull"
        else:
            continue
        key = (ztype, low, high)
        if key in seen:
            continue
        seen.add(key)
        zones.append({"type": ztype, "low": low, "high": high, "qty": qty, "chg": chg})

    if not zones:
        short_pat = re.compile(r"(\d{2},\d{3})\s*-\s*(\d{2},\d{3})\s+([\d,]+)\(([+-]?[\d,]+)\)")
        for m in short_pat.finditer(text):
            low = int(m.group(1).replace(",", ""))
            high = int(m.group(2).replace(",", ""))
            qty = float(m.group(3).replace(",", ""))
            chg = float(m.group(4).replace(",", ""))
            if not (10000 <= low <= 40000) or (high - low) not in (49, 99, 199, 299, 499):
                continue
            ztype = ("bear" if m.start() < split_pos else "bull") if split_pos != -1 else ("bear" if (ref_price and low >= ref_price) else "bull")
            key = (ztype, low, high)
            if key not in seen:
                seen.add(key)
                zones.append({"type": ztype, "low": low, "high": high, "qty": qty, "chg": chg})

    zones.sort(key=lambda z: z["low"], reverse=True)
    return zones, updated_at, data_date


def parse_ubs_cbbc_text(text: str, spot_ref: Optional[float] = None) -> Tuple[List[Dict[str, Any]], Optional[str], Optional[str]]:
    m_upd = re.search(r"最後更新時間\s*[:：]\s*(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})", text)
    updated_at = m_upd.group(1) + " HKT" if m_upd else None
    data_date = updated_at[:10] if updated_at else None

    m_spot = re.search(r"相關資產現價\s*([\d,]+\.\d+)", text)
    ref_price = parse_num(m_spot.group(1)) if m_spot else spot_ref

    split_pos = text.find("相關資產現價")
    pattern = re.compile(r"(\d{2},\d{3})\s*-\s*(\d{2},\d{3})\s+(\d+(?:,\d+)?)\s*\[([+-]?\d+(?:,\d+)?)\]")

    zones = []
    seen = set()
    for m in pattern.finditer(text):
        low = int(m.group(1).replace(",", ""))
        high = int(m.group(2).replace(",", ""))
        qty = float(m.group(3).replace(",", ""))
        chg = float(m.group(4).replace(",", ""))
        if not (10000 <= low <= 40000) or (high - low) not in (49, 99, 199, 499):
            continue
        if split_pos != -1:
            ztype = "bear" if m.start() < split_pos else "bull"
        elif ref_price is not None:
            ztype = "bear" if low >= ref_price else "bull"
        else:
            continue
        key = (ztype, low, high)
        if key in seen:
            continue
        seen.add(key)
        zones.append({"type": ztype, "low": low, "high": high, "qty": qty, "chg": chg})

    zones.sort(key=lambda z: z["low"], reverse=True)
    return zones, updated_at, data_date


def parse_chinese_qty(s: str) -> float:
    s = s.replace(",", "").strip()
    m = re.match(r"^(\d+(?:\.\d+)?)\s*(千萬|百萬|萬|M|K)?$", s, re.I)
    if not m:
        return 0.0
    val = float(m.group(1))
    unit = (m.group(2) or "").upper()
    mult = {"千萬": 1e7, "百萬": 1e6, "萬": 1e4, "M": 1e6, "K": 1e3}.get(unit, 1.0)
    return val * mult


def fetch_cbbc_zones(spot_ref: Optional[float] = None) -> Tuple[Optional[List[Dict[str, Any]]], Dict[str, Any], List[str]]:
    tried = []
    meta = {
        "source": "未能核實",
        "unitType": "unknown",
        "unitLabel": "未能核實",
        "hasDailyChg": False,
        "updatedAt": None,
        "dataDate": None,
    }

    boci_url = "https://www.bocifp.com/tc/cbbc/cbbc-hsi-os"
    tried.append(f"中銀國際 BOCI ({boci_url})")
    resp_boci, _ = polite_get(boci_url, max_retries=2)
    if resp_boci:
        txt = BeautifulSoup(resp_boci.text, "lxml").get_text(" ", strip=True)
        zones, upd, ddate = parse_boci_cbbc_text(txt, spot_ref)
        if zones:
            meta = {
                "source": "中銀國際 BOCI 恒指牛熊證街貨分佈圖（對沖期指張數）",
                "unitType": "futures_equivalent",
                "unitLabel": "張(對沖期指)",
                "hasDailyChg": True,
                "updatedAt": upd,
                "dataDate": ddate,
            }
            return zones, meta, tried

    pw_boci_txt, pw_boci_err = fetch_rendered_text_playwright(boci_url, click_selectors=["text=同意", "text=確認", "text=接受"], wait_ms=4000)
    if pw_boci_txt:
        zones, upd, ddate = parse_boci_cbbc_text(pw_boci_txt, spot_ref)
        if zones:
            meta = {
                "source": "中銀國際 BOCI 恒指牛熊證街貨分佈圖（Playwright 實時渲染·對沖期指張數）",
                "unitType": "futures_equivalent",
                "unitLabel": "張(對沖期指)",
                "hasDailyChg": True,
                "updatedAt": upd,
                "dataDate": ddate,
            }
            return zones, meta, tried
    elif pw_boci_err:
        tried.append(f"BOCI Playwright 渲染失敗 ({pw_boci_err[:60]})")

    ubs_url = "https://warrants.ubs.com/tc/cbbc/index-cbbc-outstanding"
    tried.append(f"UBS 瑞銀街貨分佈 ({ubs_url})")
    pw_ubs_txt, pw_ubs_err = fetch_rendered_text_playwright(
        ubs_url,
        click_selectors=["button:has-text('確認')", "a:has-text('確認')", "text=確認", "button:has-text('Confirm')"],
        wait_ms=5000,
    )
    if pw_ubs_txt:
        zones, upd, ddate = parse_ubs_cbbc_text(pw_ubs_txt, spot_ref)
        if zones:
            meta = {
                "source": "UBS 瑞銀牛熊證街貨分佈圖（Playwright 實時渲染·對沖期指張數）",
                "unitType": "futures_equivalent",
                "unitLabel": "張(對沖期指)",
                "hasDailyChg": True,
                "updatedAt": upd,
                "dataDate": ddate,
            }
            return zones, meta, tried
    elif pw_ubs_err:
        tried.append(f"UBS Playwright 渲染失敗 ({pw_ubs_err[:60]})")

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
                ztype = "bull" if "牛" in kind_txt else ("bear" if "熊" in kind_txt else "")
                if not ztype:
                    continue
                call_px = parse_num(cols[3])
                if call_px is None or not (10000 <= call_px <= 40000):
                    continue
                qty_shares = 0.0
                for c in cols[6:9]:
                    if any(u in c for u in ("萬", "万", "百萬", "百万", "千萬", "千万", "M")):
                        qty_shares = parse_chinese_qty(c.replace("万", "萬"))
                        break
                if qty_shares <= 0:
                    continue
                low = int(call_px // 100) * 100
                key = (ztype, low)
                buckets[key] = buckets.get(key, 0.0) + (qty_shares / 10000.0)

            if buckets:
                zones = [
                    {"type": ztype, "low": low, "high": low + 99, "qty": round(wan, 1), "chg": None}
                    for (ztype, low), wan in sorted(buckets.items(), key=lambda x: x[0][1], reverse=True)
                ]
                meta = {
                    "source": "etnet 恒指牛熊證表（萬股聚合，僅佔比有效，不可與期指張數直接比）",
                    "unitType": "ten_thousand_shares_est",
                    "unitLabel": "萬股(聚合)",
                    "hasDailyChg": False,
                    "updatedAt": None,
                    "dataDate": None,
                }
                return zones, meta, tried
        except Exception:
            pass

    return None, meta, tried


# ==========================================
# 四、港股市寬（etnet 行業升跌一覽全市場加總）
# ==========================================
def fetch_breadth_etnet() -> Tuple[Dict[str, Any], List[str]]:
    url = "https://www.etnet.com.hk/www/tc/stocks/industry_adu.php"
    tried = [f"etnet 行業升跌一覽 ({url})"]
    out = {
        "up": None, "down": None, "unchanged": None, "noTrade": None,
        "upRatioPct": None, "updatedAt": None, "source": "未能核實"
    }
    resp, _ = polite_get(url)
    if not resp:
        return out, tried
    try:
        soup = BeautifulSoup(resp.text, "lxml")
        txt = soup.get_text(" ", strip=True)
        m_upd = re.search(r"更新日期為\s*(\d{2}/\d{2}/\d{4}\s*\d{2}:\d{2})", txt)
        updated_at = m_upd.group(1) if m_upd else None

        up_sum = down_sum = unch_sum = notrade_sum = matched_rows = 0
        for tr in soup.select("table tr"):
            tds = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
            pct_idx = next((i for i, c in enumerate(tds) if re.match(r"^[+-]?\d+\.\d+%$", c)), None)
            if pct_idx is None or len(tds) < pct_idx + 5:
                continue
            vals = []
            valid = True
            for c in tds[pct_idx + 1 : pct_idx + 5]:
                if c in ("", "-"):
                    vals.append(0)
                elif re.match(r"^\d+$", c):
                    vals.append(int(c))
                else:
                    valid = False
                    break
            if valid:
                up_sum += vals[0]
                down_sum += vals[1]
                unch_sum += vals[2]
                notrade_sum += vals[3]
                matched_rows += 1

        if matched_rows < 5:
            up_sum = down_sum = unch_sum = notrade_sum = matched_rows = 0
            for m in re.finditer(r"[+-]\d+\.\d{3}%\s+(\d+)\s+(\d+)\s+(\d+)\s+(\d+)?\s+[\d,]{5,}", txt):
                up_sum += int(m.group(1))
                down_sum += int(m.group(2))
                unch_sum += int(m.group(3))
                notrade_sum += int(m.group(4)) if m.group(4) else 0
                matched_rows += 1

        if matched_rows >= 5 and (up_sum + down_sum) > 0:
            out = {
                "up": up_sum,
                "down": down_sum,
                "unchanged": unch_sum,
                "noTrade": notrade_sum,
                "upRatioPct": round(up_sum / (up_sum + down_sum) * 100.0, 1),
                "updatedAt": updated_at,
                "source": f"etnet 行業升跌一覽 ({matched_rows}行業加總)",
            }
    except Exception:
        pass
    return out, tried


# ==========================================
# 五、南向資金（首選 HKEX 官方當日數據 data_tab_daily_YYYYMMDDe.js 港元口徑 ＋ 嚴格日期一致防呆）
# ==========================================
ETF_NAME_KEYWORDS = (
    "ETF", "TRACKER", "CSOP", "ISHARES", "CHINAAMC", "PREMIA", "GLOBAL X",
    "BOSERA", "E FUND", "SAMSUNG", "VALUE PARTNERS", "HANG SENG H", "HSCEI",
    "盈富", "南方", "華夏", "安碩", "恒生中國企業", "恒生科技", "三星", "博時", "易方達"
)


def is_hk_etf(code_str: str, name_str: str) -> bool:
    digits = re.sub(r"\D", "", str(code_str or ""))
    if digits:
        code = int(digits)
        if (
            (2800 <= code <= 2849)
            or (3000 <= code <= 3199)
            or (3400 <= code <= 3499)
            or (9000 <= code <= 9199)
            or (9800 <= code <= 9849)
            or (82800 <= code <= 83199)
        ):
            return True
    upper_name = str(name_str or "").upper()
    return any(kw in upper_name for kw in ETF_NAME_KEYWORDS)


def parse_hkex_stock_connect_js(js_text: str) -> Optional[Dict[str, Any]]:
    m = re.search(r"tabData\s*=\s*(\[.*\])", js_text, re.S)
    if not m:
        return None
    raw_json = m.group(1).strip().rstrip(";")
    try:
        arr = json.loads(raw_json)
    except Exception:
        return None

    sh_net_hkd_b = None
    sz_net_hkd_b = None
    found_date = None
    top10_channels_parsed = 0
    etf_items: List[Dict[str, Any]] = []

    for block in arr:
        if not isinstance(block, dict):
            continue
        market = str(block.get("market", "")).upper()
        if "SOUTHBOUND" not in market:
            continue
        channel = "SSE" if ("SSE" in market or "SHANGHAI" in market) else ("SZSE" if ("SZSE" in market or "SHENZHEN" in market) else market)
        if block.get("date"):
            found_date = str(block.get("date"))[:10]

        buy_mil = sell_mil = None
        for tbl in block.get("content", []):
            style = tbl.get("style")
            table_obj = tbl.get("table", {})
            tr_list = table_obj.get("tr", [])
            schema = table_obj.get("schema", [[]])

            if style == 1:
                flat_vals = []
                for r in tr_list:
                    tds = r.get("td", [])
                    if tds and isinstance(tds[0], list) and tds[0]:
                        flat_vals.append(tds[0][0])
                    elif tds and isinstance(tds[0], str):
                        flat_vals.append(tds[0])

                labels = [str(x).lower() for x in schema[0]] if (schema and isinstance(schema[0], list)) else []
                for idx, lbl in enumerate(labels):
                    if idx < len(flat_vals):
                        if "buy trade value" in lbl and "buy + sell" not in lbl:
                            buy_mil = parse_num(flat_vals[idx])
                        elif "sell trade value" in lbl and "buy + sell" not in lbl:
                            sell_mil = parse_num(flat_vals[idx])

                if buy_mil is None and sell_mil is None and len(flat_vals) >= 3:
                    v0 = parse_num(flat_vals[0])
                    v1 = parse_num(flat_vals[1])
                    v2 = parse_num(flat_vals[2])
                    if v0 is not None and v1 is not None and v2 is not None and abs((v1 + v2) - v0) <= max(5.0, v0 * 0.01):
                        buy_mil, sell_mil = v1, v2

            elif style == 2:
                parsed_rows_this_channel = 0
                for r in tr_list:
                    tds = r.get("td", [])
                    if not tds:
                        continue
                    row_cells = tds[0] if (isinstance(tds[0], list)) else tds
                    if not isinstance(row_cells, list) or len(row_cells) < 5:
                        continue
                    code_raw = str(row_cells[1]).strip()
                    name_raw = str(row_cells[2]).strip()
                    buy_hkd = parse_num(row_cells[3])
                    sell_hkd = parse_num(row_cells[4])
                    if buy_hkd is None or sell_hkd is None:
                        continue
                    parsed_rows_this_channel += 1
                    if is_hk_etf(code_raw, name_raw):
                        net_bil = round((buy_hkd - sell_hkd) / 1e8, 2)
                        etf_items.append({
                            "channel": channel,
                            "code": code_raw.zfill(5) if code_raw.isdigit() else code_raw,
                            "name": name_raw,
                            "buyBil": round(buy_hkd / 1e8, 2),
                            "sellBil": round(sell_hkd / 1e8, 2),
                            "netBil": net_bil,
                        })
                if parsed_rows_this_channel >= 1:
                    top10_channels_parsed += 1

        if buy_mil is not None and sell_mil is not None:
            net_bil = round((buy_mil - sell_mil) / 100.0, 2)
            if channel == "SSE":
                sh_net_hkd_b = net_bil
            elif channel == "SZSE":
                sz_net_hkd_b = net_bil

    if sh_net_hkd_b is not None and sz_net_hkd_b is not None:
        total_net = round(sh_net_hkd_b + sz_net_hkd_b, 2)
        breakdown_ok = top10_channels_parsed >= 2
        etf_net = round(sum(x["netBil"] for x in etf_items), 2) if breakdown_ok else None
        non_etf_net = round(total_net - etf_net, 2) if (breakdown_ok and etf_net is not None) else None
        effective_net = round(non_etf_net + etf_net * 0.20, 2) if (breakdown_ok and etf_net is not None and non_etf_net is not None) else None
        return {
            "date": found_date,
            "shNetBil": sh_net_hkd_b,
            "szNetBil": sz_net_hkd_b,
            "totalNetBil": total_net,
            "etfBreakdownAvailable": breakdown_ok,
            "etfNetBil": etf_net,
            "nonEtfNetBil": non_etf_net,
            "effectiveNetBil": effective_net,
            "etfItems": etf_items,
            "currency": "億港元",
        }
    return None


def parse_etnet_quota_latest(text: str) -> Optional[Dict[str, Any]]:
    m = re.search(
        r"(\d{2}/\d{2}/\d{4})\s+\S+\s+([\d,.]+)\s*億\s+[\d,]+\s+([\d,.]+)\s*億\s+[\d,]+\s+([\d,.]+)\s*億",
        text,
    )
    if not m:
        return None
    d_parts = m.group(1).split("/")
    iso_date = f"{d_parts[2]}-{d_parts[1]}-{d_parts[0]}"
    buy_b = float(m.group(2).replace(",", ""))
    sell_b = float(m.group(3).replace(",", ""))
    return {
        "date": iso_date,
        "netBil": round(buy_b - sell_b, 2),
    }


def fetch_southbound_strict(trade_date: str) -> Tuple[Dict[str, Any], List[str]]:
    tried: List[str] = []
    out: Dict[str, Any] = {
        "date": None,
        "shNetBil": None,
        "szNetBil": None,
        "totalNetBil": None,
        "etfBreakdownAvailable": False,
        "etfNetBil": None,
        "nonEtfNetBil": None,
        "effectiveNetBil": None,
        "etfItems": [],
        "currency": "億港元",
        "isStale": False,
        "staleNote": None,
        "source": "未能核實",
    }

    yyyymmdd = trade_date.replace("-", "")
    hkex_sc_url = f"https://www.hkex.com.hk/eng/csm/DailyStat/data_tab_daily_{yyyymmdd}e.js"
    tried.append(f"HKEX 官方港股通當日統計 ({hkex_sc_url})")
    resp_hk, _ = polite_get(hkex_sc_url, max_retries=2)
    if resp_hk and "tabData" in resp_hk.text:
        parsed = parse_hkex_stock_connect_js(resp_hk.text)
        if parsed and (parsed["date"] in (None, trade_date)):
            out = {
                "date": trade_date,
                "shNetBil": parsed["shNetBil"],
                "szNetBil": parsed["szNetBil"],
                "totalNetBil": parsed["totalNetBil"],
                "etfBreakdownAvailable": parsed["etfBreakdownAvailable"],
                "etfNetBil": parsed["etfNetBil"],
                "nonEtfNetBil": parsed["nonEtfNetBil"],
                "effectiveNetBil": parsed["effectiveNetBil"],
                "etfItems": parsed["etfItems"],
                "currency": "億港元",
                "isStale": False,
                "staleNote": None,
                "source": f"HKEX 官方港股通日報（滬+深總額及十大活躍 ETF 分解，{trade_date} 億港元）",
            }
            return out, tried

    sh_url = "https://www.etnet.com.hk/www/tc/ashares/quota.php?market=sh&type=southbound"
    sz_url = "https://www.etnet.com.hk/www/tc/ashares/quota.php?market=sz&type=southbound"
    tried.append(f"etnet 港股通-滬 ({sh_url})")
    tried.append(f"etnet 港股通-深 ({sz_url})")

    sh_data = sz_data = None
    resp_sh, _ = polite_get(sh_url)
    if resp_sh:
        sh_data = parse_etnet_quota_latest(BeautifulSoup(resp_sh.text, "lxml").get_text(" ", strip=True))
    if not sh_data:
        resp_sh2, _ = polite_get("https://www.etnet.com.hk/www/tc/ashares/quota")
        if resp_sh2:
            sh_data = parse_etnet_quota_latest(BeautifulSoup(resp_sh2.text, "lxml").get_text(" ", strip=True))

    resp_sz, _ = polite_get(sz_url)
    if resp_sz:
        sz_data = parse_etnet_quota_latest(BeautifulSoup(resp_sz.text, "lxml").get_text(" ", strip=True))

    if sh_data and sz_data and sh_data["date"] == sz_data["date"]:
        if sh_data["date"] == trade_date:
            out = {
                "date": sh_data["date"],
                "shNetBil": sh_data["netBil"],
                "szNetBil": sz_data["netBil"],
                "totalNetBil": round(sh_data["netBil"] + sz_data["netBil"], 2),
                "etfBreakdownAvailable": False,
                "etfNetBil": None,
                "nonEtfNetBil": None,
                "effectiveNetBil": None,
                "etfItems": [],
                "currency": "億人民幣",
                "isStale": False,
                "staleNote": None,
                "source": f"etnet 港股通額度（滬+深總額，無 ETF 分解明細，{sh_data['date']} 億人民幣）",
            }
        else:
            stale_sum = round(sh_data["netBil"] + sz_data["netBil"], 2)
            out["date"] = sh_data["date"]
            out["isStale"] = True
            out["staleNote"] = f"etnet 僅更新至 {sh_data['date']}（{stale_sum:+.2f}億人民幣），非交易日 {trade_date} 數據，依防舊扮新規則拒用"
            out["source"] = "未能核實（當日數據未更新）"

    return out, tried


# ==========================================
# 六、技術指標程式實算（EMA20 / MACD / RSI14 / ATR14）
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

    macd_line = [(a - b if (a is not None and b is not None) else None) for a, b in zip(ema12_arr, ema26_arr)]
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
        trs = [
            max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1]))
            for i in range(1, len(ohlcv))
        ]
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


def calc_honest_completeness(trade_date: str, spot: Dict, ind: Dict, fut: Dict, cbbc_zones: Optional[List], cbbc_meta: Dict, breadth: Dict, sb: Dict) -> Dict[str, Any]:
    """嚴格逐項實計完整度（88 項）：任何日期不符嘅舊數據一律計 0 分，絕不虛報 88/88。"""
    breakdown = {
        "spot_ohlcv": 0,   # max 16
        "indicators": 0,   # max 12
        "futures_oi": 0,   # max 34
        "cbbc": 0,         # max 14
        "breadth": 0,      # max 6
        "southbound": 0,   # max 6
    }
    if spot.get("open") is not None: breakdown["spot_ohlcv"] += 3
    if spot.get("high") is not None: breakdown["spot_ohlcv"] += 3
    if spot.get("low") is not None: breakdown["spot_ohlcv"] += 3
    if spot.get("close") is not None: breakdown["spot_ohlcv"] += 4
    if spot.get("prevClose") is not None: breakdown["spot_ohlcv"] += 3

    for k in ("ema20", "macdHist", "rsi14", "atr14"):
        if ind.get(k) is not None:
            breakdown["indicators"] += 3

    hkex_fresh = (fut.get("hkexReportDate") == trade_date)
    if fut.get("dayClose") is not None: breakdown["futures_oi"] += 4
    if hkex_fresh and fut.get("settlement") is not None: breakdown["futures_oi"] += 4
    if fut.get("nightClose") is not None: breakdown["futures_oi"] += 4
    if fut.get("dayClose") is not None and spot.get("close") is not None: breakdown["futures_oi"] += 4
    if hkex_fresh and fut.get("oi") is not None: breakdown["futures_oi"] += 4
    if hkex_fresh and fut.get("oiChg") is not None: breakdown["futures_oi"] += 4
    if fut.get("volume") is not None: breakdown["futures_oi"] += 3
    if fut.get("vol20Avg") is not None: breakdown["futures_oi"] += 3
    if hkex_fresh and fut.get("nextMonthOiRatio") is not None: breakdown["futures_oi"] += 4

    # 牛熊街貨必須日期等於 trade_date 先俾 14 分滿分
    cbbc_fresh = bool(cbbc_zones) and (cbbc_meta.get("dataDate") == trade_date)
    if cbbc_fresh:
        breakdown["cbbc"] += 6
        if cbbc_meta.get("unitType") == "futures_equivalent":
            breakdown["cbbc"] += 4
        if cbbc_meta.get("hasDailyChg"):
            breakdown["cbbc"] += 4

    if breadth.get("up") is not None and breadth.get("down") is not None:
        breakdown["breadth"] = 6

    # 南向資金必須日期等於 trade_date 且非 stale 先俾 6 分！
    if sb.get("totalNetBil") is not None and not sb.get("isStale") and sb.get("date") == trade_date:
        breakdown["southbound"] = 6

    return {"verified": sum(breakdown.values()), "total": 88, "breakdown": breakdown}


# ==========================================
# 七、事件日自動偵測（指數換馬日／四巫日／MSCI／期指結算警示）
# ==========================================
def detect_event_day(trade_date: str) -> Dict[str, Any]:
    out = {
        "isEventDay": False,
        "eventType": "normal",
        "eventLabel": "普通交易日",
        "note": None,
    }
    try:
        dt = datetime.strptime(trade_date, "%Y-%m-%d")
    except Exception:
        return out

    m, d, wd = dt.month, dt.day, dt.weekday()

    if m in (3, 6, 9, 12) and wd == 4 and 15 <= d <= 21:
        return {
            "isEventDay": True,
            "eventType": "index_rebalance",
            "eventLabel": "指數換馬日（富時／標普季度調整＋四巫日）",
            "note": "尾市競價成交與南向資金流受被動指數換倉顯著扭曲，不完全代表主動睇好／睇淡，僅作事件日扭曲標註（資金分改採非ETF 100%＋ETF 20% 分解口徑，絕不疊加乘 0.5 重複打折）。",
        }

    if m in (3, 6, 9, 12) and wd == 4 and 1 <= d <= 7:
        return {
            "isEventDay": True,
            "eventType": "hsi_rebalance",
            "eventLabel": "恒指季度換馬參考日（首個星期五）",
            "note": "恒指／國指／科指季度成分股及權重調整生效前收市競價，成交與南向流易受換倉扭曲，僅作事件日扭曲標註（資金分採非ETF 100%＋ETF 20% 分解口徑，不疊加乘 0.5）。",
        }

    if m in (2, 5, 8, 11) and wd < 5:
        nxt = dt + timedelta(days=1)
        while nxt.weekday() >= 5:
            nxt += timedelta(days=1)
        if nxt.month != m:
            return {
                "isEventDay": True,
                "eventType": "msci_rebalance",
                "eventLabel": "MSCI 指數換馬日（月末最後交易日）",
                "note": "MSCI 指數權重調整收市競價易導致成交激增及南向資金失真，僅作事件日扭曲標註（資金分改採非ETF 100%＋ETF 20% 分解口徑，絕不疊加乘 0.5 重複打折）。",
            }

    return out


def main() -> None:
    now_hkt = datetime.now(HKT)
    collected_at = now_hkt.strftime("%Y-%m-%d %H:%M HKT")
    unverified: List[Dict[str, Any]] = []

    ohlcv, hsi_source, hsi_tried = fetch_hsi_ohlcv()
    spot_by_date: Dict[str, float] = {}
    if not ohlcv:
        unverified.append({"item": "恒生指數日線 OHLCV", "tried": hsi_tried, "reason": "未能核實"})
        trade_date = now_hkt.strftime("%Y-%m-%d")
        spot = {"open": None, "high": None, "low": None, "close": None, "prevClose": None, "source": "未能核實"}
        indicators = {"ema20": None, "macdHist": None, "rsi14": None, "atr14": None}
    else:
        for row in ohlcv:
            spot_by_date[row["date"]] = row["close"]
        latest = ohlcv[-1]
        prev = ohlcv[-2] if len(ohlcv) >= 2 else latest
        trade_date = latest["date"]

        # yfinance prevClose 與本地存檔前一日 close 交叉對照
        prev_close_val = prev["close"]
        prev_file = f"data/{prev['date']}.json"
        prev_ref_close = None
        if os.path.exists(prev_file):
            try:
                with open(prev_file, "r", encoding="utf-8") as f:
                    prev_ref_close = json.load(f).get("spot", {}).get("close")
            except Exception:
                prev_ref_close = None
        prev_close_diff = (
            round(prev_close_val - prev_ref_close, 2)
            if isinstance(prev_ref_close, (int, float)) else None
        )
        if prev_close_diff is not None and abs(prev_close_diff) > 5.0:
            unverified.append({
                "item": f"前日收市價對照（{prev['date']}）",
                "tried": ["yfinance ^HSI", prev_file],
                "reason": f"yfinance prevClose={prev_close_val} 與本地存檔 {prev_ref_close} 相差 {prev_close_diff:+.2f} 點",
            })

        spot = {
            "open": latest["open"], "high": latest["high"], "low": latest["low"],
            "close": latest["close"], "prevClose": prev_close_val,
            "prevCloseRef": prev_ref_close, "prevCloseDiff": prev_close_diff,
            "source": hsi_source,
        }
        indicators = calc_indicators(ohlcv)

    futures, fut_tried = fetch_futures_combined(trade_date, spot_by_date)
    if futures.get("hkexIsStale"):
        unverified.append({
            "item": f"當日 HKEX 期指日報（{trade_date}）",
            "tried": fut_tried,
            "reason": f"HKEX 日報尚未更新至 {trade_date}（最新僅有 {futures.get('hkexReportDate')}），已保留歷史均量／基差基線並清空當日結算/OI/增減",
        })
    if futures["dayClose"] is None:
        unverified.append({"item": "當月恒指期貨日市收市價", "tried": fut_tried[:2], "reason": "未能核實"})
    if futures["settlement"] is None:
        unverified.append({"item": "當月期指結算價", "tried": fut_tried, "reason": "未能核實"})
    if futures["nightClose"] is None:
        unverified.append({"item": "夜期收市價", "tried": fut_tried[:2], "reason": "未能核實"})
    if futures["oi"] is None or futures["oiChg"] is None:
        unverified.append({"item": "當月期指未平倉量 (OI) 或單日增減", "tried": fut_tried, "reason": "部分未能核實"})
    if futures["vol20Avg"] is None:
        unverified.append({"item": "期指 20 日均量", "tried": ["HKEX 官方日報回補"], "reason": "歷史樣本不足 5 日，未能核實"})

    cbbc_zones, cbbc_meta, cbbc_tried = fetch_cbbc_zones(spot.get("close"))
    cbbc_date = cbbc_meta.get("dataDate")
    cbbc_is_fresh = bool(cbbc_zones) and (cbbc_date == trade_date)
    cbbc_stale_note = None
    if not cbbc_zones:
        unverified.append({"item": "牛熊證 100 點區間街貨分佈", "tried": cbbc_tried, "reason": "未能核實（可於分頁⑦貼上）"})
    elif not cbbc_is_fresh:
        cbbc_stale_note = f"僅取得 {cbbc_date or '未知日期'} 街貨（更新 {cbbc_meta.get('updatedAt')}），非 {trade_date} 最終收市口徑"
        unverified.append({
            "item": f"牛熊證街貨分佈（{trade_date} 當日口徑）",
            "tried": cbbc_tried,
            "reason": cbbc_stale_note,
        })
    elif cbbc_meta.get("unitType") != "futures_equivalent":
        unverified.append({"item": "牛熊證對沖期指張數口徑及當日增減", "tried": cbbc_tried, "reason": "BOCI 與 UBS 均受限，已降級為 etnet 萬股聚合"})

    breadth, breadth_tried = fetch_breadth_etnet()
    if breadth["up"] is None:
        unverified.append({"item": "港股市寬（升跌家數）", "tried": breadth_tried, "reason": "未能核實"})

    southbound, sb_tried = fetch_southbound_strict(trade_date)
    if southbound["totalNetBil"] is None or southbound.get("isStale") or southbound.get("date") != trade_date:
        reason = southbound.get("staleNote") or f"未能取得 {trade_date} 當日港股通淨買賣數據"
        unverified.append({"item": f"南向資金（{trade_date} 當日淨流入）", "tried": sb_tried, "reason": reason})
    elif not southbound.get("etfBreakdownAvailable"):
        unverified.append({
            "item": f"南向資金 ETF／非 ETF 分解明細（{trade_date}）",
            "tried": sb_tried,
            "reason": "僅取得總額，未能取得十大活躍 ETF 買賣明細，資金分暫僅能以原始總額對照",
        })

    event_day = detect_event_day(trade_date)
    completeness = calc_honest_completeness(trade_date, spot, indicators, futures, cbbc_zones, cbbc_meta, breadth, southbound)

    snapshot = {
        "schemaVersion": "V4.7-Final",
        "eventDay": event_day,
        "mode": "github_auto",
        "tradeDate": trade_date,
        "collectedAt": collected_at,
        "cbbcDataDate": cbbc_date or (trade_date if cbbc_zones else None),
        "cbbcUpdatedAt": cbbc_meta.get("updatedAt") or (collected_at if cbbc_zones else None),
        "completeness": completeness,
        "spot": spot,
        "futures": futures,
        "indicators": indicators,
        "breadth": breadth,
        "southbound": southbound,
        "ohlcv": ohlcv[-40:] if ohlcv else [],
        "cbbc": {
            "source": cbbc_meta["source"],
            "unitType": cbbc_meta["unitType"],
            "unitLabel": cbbc_meta["unitLabel"],
            "hasDailyChg": cbbc_meta["hasDailyChg"],
            "isStale": bool(cbbc_zones) and (not cbbc_is_fresh),
            "staleNote": cbbc_stale_note,
            "zones": cbbc_zones or [],
        },
        "unverified": unverified,
    }

    os.makedirs("data", exist_ok=True)
    with open("data/latest.json", "w", encoding="utf-8") as f:
        json.dump(snapshot, f, ensure_ascii=False, indent=2)
    with open(f"data/{trade_date}.json", "w", encoding="utf-8") as f:
        json.dump(snapshot, f, ensure_ascii=False, indent=2)

    dates = sorted(
        [fn[:-5] for fn in os.listdir("data") if re.match(r"^\d{4}-\d{2}-\d{2}\.json$", fn)],
        reverse=True,
    )
    with open("data/index.json", "w", encoding="utf-8") as f:
        json.dump({"updatedAt": collected_at, "dates": dates}, f, ensure_ascii=False, indent=2)

    print(
        f"[V4.7-Final Collector] 完成：{trade_date} | 現貨={spot['close']} | 期指={futures['dayClose']} "
        f"| HKEX日期={futures['hkexReportDate']}(stale={futures['hkexIsStale']}) "
        f"| 街貨={cbbc_meta['unitLabel']}({len(cbbc_zones or [])}區, date={cbbc_date}, stale={not cbbc_is_fresh}) "
        f"| 南向={southbound['totalNetBil']} {southbound['currency']} (date={southbound['date']}, stale={southbound['isStale']}) "
        f"| 誠實完整度 {completeness['verified']}/88 | 未能核實={len(unverified)}項 | merge={len(merged_notes)}"
    )


if __name__ == "__main__":
    main()
