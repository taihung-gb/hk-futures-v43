#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
港股期貨審查員 V4.8.3 — 兩月合計淨 OI ＋ 轉倉高峰識別 ＋ HKEX 臨時版攔截 ＋ 自動回測腳本
V4.7 定版核心修正（針對獨立審查挑錯）：
1. 南向資金改以 HKEX 官方當日 Stock Connect 統計 (data_tab_daily_YYYYMMDDe.js，港元口徑) 為首選，
   直接以「買入成交額 − 賣出成交額」計算當日滬＋深港股通淨流入（億港元）。
2. 強制「防舊扮新」日期核對閘門：
   若南向數據日期 != 交易日 (tradeDate)，嚴格禁止代入資金評分，totalNetBil 強制設為 None，
   誠實完整度扣除南向 6 分（絕不虛報 88/88），並強制寫入「未能核實清單」。
3. 保留 V4.5 已驗證成功嘅 BOCI/UBS 對沖期指張數（Playwright）及 HKEX 20 日均量回補。
"""

import json
import math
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


def get_max_existing_trade_date(data_dir: str = "data", max_allowed_date: Optional[str] = None) -> Optional[str]:
    """掃描 data/YYYY-MM-DD.json 取得已保存之最新有效交易日（防時間倒流基準）。"""
    if not os.path.isdir(data_dir):
        return None
    valid = []
    for fn in os.listdir(data_dir):
        if re.match(r"^\d{4}-\d{2}-\d{2}\.json$", fn):
            d_str = fn[:-5]
            if max_allowed_date is None or d_str <= max_allowed_date:
                valid.append(d_str)
    return max(valid) if valid else None


def fetch_hsi_ohlcv(data_dir: str = "data", today_hkt: Optional[str] = None) -> Tuple[Optional[List[Dict[str, Any]]], str, List[str]]:
    """
    V4.8.1 多源擇新防倒退：
    同時比對 Yahoo Finance (yfinance ^HSI) 與 騰訊財經 (hkHSI)，
    永遠揀選最新交易日期 (rows[-1]["date"]) 嗰份日線，徹底避免 Yahoo 深夜快取倒退返去 2 日前。
    若所有線上源都短暫落後於本地已保存之最新交易日，則保留該交易日已核實之 OHLCV 唔倒退。
    """
    tried: List[str] = []
    candidates: List[Tuple[str, int, int, List[Dict[str, Any]], str]] = []
    # tuple: (latest_date, bar_count, priority, rows, source_name)

    rows_yf, src_yf = fetch_hsi_yfinance()
    if rows_yf:
        candidates.append((rows_yf[-1]["date"], len(rows_yf), 2, rows_yf, src_yf))
    else:
        tried.append(src_yf)

    rows_tx, src_tx = fetch_hsi_tencent()
    if rows_tx:
        candidates.append((rows_tx[-1]["date"], len(rows_tx), 1, rows_tx, src_tx))
    else:
        tried.append(src_tx)

    # 檢查本地 data/ 已保存之最新日期，防止所有外部源短暫回滾
    max_local_date = get_max_existing_trade_date(data_dir, today_hkt)
    best_online_date = max((c[0] for c in candidates), default="")

    if max_local_date and best_online_date < max_local_date:
        local_path = os.path.join(data_dir, f"{max_local_date}.json")
        try:
            with open(local_path, "r", encoding="utf-8") as fh:
                prev_snap = json.load(fh)
            prev_ohlcv = prev_snap.get("ohlcv") or []
            if prev_ohlcv and prev_ohlcv[-1].get("date") == max_local_date:
                prev_src = (prev_snap.get("spot") or {}).get("source") or "本地已核實日線"
                tried.append(f"線上源最新僅 {best_online_date or '無'}，低於已保存 {max_local_date}，已防倒退保留本地日線")
                candidates.append((max_local_date, len(prev_ohlcv), 0, prev_ohlcv, f"{prev_src}（防倒退保留）"))
        except Exception:
            pass

    if candidates:
        # 先比最新日期，再比是否夠計算指標 (>=26日)，最後比優先序
        candidates.sort(key=lambda c: (c[0], 1 if c[1] >= 26 else 0, c[2]), reverse=True)
        best = candidates[0]
        return best[3], best[4], tried

    single, src_et = fetch_hsi_etnet_spot()
    if single:
        return [single], src_et, tried
    tried.append(src_et)

    return None, "未能核實", tried


# ==========================================
# 二、恒指期貨：HKEX 官方日報 + 20 日均量自動回補 + etnet 實時
# ==========================================
def parse_hkex_hsif_report(text: str) -> Optional[Dict[str, Any]]:
    """
    解析 HKEX 官方恒指期貨日報 (hsifYYMMDD.htm)：
    - 嚴格辨識標題狀態：(Final) 終版 vs (Provisional) 臨時版
    - 保留 t1Close 僅作參考記錄，但嚴禁當作當日收市後夜期 (nightClose)
    """
    is_provisional = bool(re.search(r"\(\s*PROVISIONAL\s*\)", text, re.I))
    is_final = (not is_provisional) and bool(re.search(r"\(\s*FINAL\s*\)", text, re.I))
    report_status = "Provisional" if is_provisional else ("Final" if is_final else "Unknown")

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
            "prevAhtOpen": parse_num(m.group(2)), "prevAhtHigh": parse_num(m.group(3)),
            "prevAhtLow": parse_num(m.group(4)), "t1Close": parse_num(m.group(5)),
            "t1Vol": int(parse_num(m.group(6)) or 0),
            "dayOpen": parse_num(m.group(7)), "dayHigh": parse_num(m.group(8)),
            "dayLow": parse_num(m.group(9)), "dayVol": int(parse_num(m.group(10)) or 0),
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

    combined_oi = (front["oi"] + nxt["oi"]) if nxt else front["oi"]
    combined_oi_chg = (front["oiChg"] + nxt["oiChg"]) if nxt else front["oiChg"]

    return {
        "reportStatus": report_status,
        "isFinal": is_final,
        "isProvisional": is_provisional,
        "frontMonth": front["month"],
        "settlement": front["settlement"],
        "t1Close": front["t1Close"] if front["t1Close"] and front["t1Close"] > 0 else None,
        "prevAhtClose": front["t1Close"] if front["t1Close"] and front["t1Close"] > 0 else None,
        "dayOpen": front["dayOpen"], "dayHigh": front["dayHigh"], "dayLow": front["dayLow"],
        "dayVolume": front["dayVol"],
        "combinedVolume": front["combinedVol"],
        "oi": front["oi"],
        "oiChg": front["oiChg"],
        "totalOi": total_oi,
        "nextMonth": nxt["month"] if nxt else None,
        "nextMonthOi": nxt["oi"] if nxt else None,
        "nextMonthOiChg": nxt["oiChg"] if nxt else None,
        "nextMonthOiRatio": next_ratio,
        "combinedOi": combined_oi,
        "combinedOiChg": combined_oi_chg,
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
            # 近 2 個交易日若緩存非 Final 終版，或缺少 V4.8.3 兩月合計淨 OI 欄位，自動重抓升級
            if delta > 2 or (records[d_str].get("isFinal") is True and "combinedOiChg" in records[d_str]):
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

    # V4.8.2 雙重檢查：HKEX 臨時版標記 + 與前一交易日 OI／OI增減完全重複檢查
    oi_is_provisional = False
    oi_unverified_reason = None
    report_status = latest_rec.get("reportStatus", "Unknown") if latest_rec else None
    if latest_rec:
        is_prov_tag = bool(latest_rec.get("isProvisional"))
        oi_dup_prev = False
        prev_date_str = None
        if len(valid_dates) >= 2:
            prev_date_str = valid_dates[1]
            prev_rec = trimmed_records[prev_date_str]
            same_month = latest_rec.get("frontMonth") == prev_rec.get("frontMonth")
            same_oi = (latest_rec.get("oi") is not None) and (latest_rec.get("oi") == prev_rec.get("oi"))
            same_oichg = (latest_rec.get("oiChg") is not None) and (latest_rec.get("oiChg") == prev_rec.get("oiChg"))
            same_total = (latest_rec.get("totalOi") is not None) and (latest_rec.get("totalOi") == prev_rec.get("totalOi"))
            if same_month and same_oi and same_oichg and (latest_rec.get("oiChg") != 0 or same_total):
                oi_dup_prev = True

        if is_prov_tag and oi_dup_prev:
            oi_is_provisional = True
            oi_unverified_reason = (
                f"HKEX 日報標示為 Provisional 臨時版，且 OI ({latest_rec.get('oi')})／增減 ({latest_rec.get('oiChg')}) "
                f"與上日 ({prev_date_str}) 完全重複；已保留當日結算價與成交量並清空 OI"
            )
        elif is_prov_tag:
            oi_is_provisional = True
            oi_unverified_reason = "HKEX 日報標示為 Provisional 臨時版（未平倉量尚未最終結算）；已保留當日結算價與成交量並清空 OI"
        elif oi_dup_prev:
            oi_is_provisional = True
            oi_unverified_reason = (
                f"HKEX 日報 OI ({latest_rec.get('oi')}) 與增減 ({latest_rec.get('oiChg')}) 與上日 ({prev_date_str}) 完全相同，"
                f"疑似臨時版沿用昨日舊數；已保留當日結算價與成交量並清空 OI"
            )

    stats = {
        "latestDate": latest_date,
        "reportStatus": report_status,
        "oiIsProvisional": oi_is_provisional,
        "oiUnverifiedReason": oi_unverified_reason,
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
        "nextMonth": None,
        "nextMonthOi": None,
        "nextMonthOiChg": None,
        "nextMonthOiRatio": None,
        "combinedOi": None,
        "combinedOiChg": None,
        "frontMonth": None,
        "hkexReportDate": None,
        "hkexReportStatus": None,
        "hkexIsStale": False,
        "hkexOiProvisional": False,
        "hkexOiProvisionalReason": None,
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
        out["hkexReportDate"] = hk_stats["latestDate"]
        out["hkexReportStatus"] = hk_stats.get("reportStatus")
        out["vol20Avg"] = hk_stats["vol20Avg"]
        out["volSampleDays"] = hk_stats["volSampleDays"]
        out["avgBasis5d"] = hk_stats["avgBasis5d"]
        out["avgBasis20d"] = hk_stats["avgBasis20d"]
        if hk_stats["latestDate"] == trade_date:
            out["hkexIsStale"] = False
            out["frontMonth"] = latest_rec["frontMonth"]
            out["settlement"] = latest_rec["settlement"]
            if latest_rec["combinedVolume"]:
                out["volume"] = latest_rec["combinedVolume"]
            # V4.8.2 嚴格口徑隔離：絕不用 HKEX 日報之 t1Close（屬前一晚開市前時段）冒充當晚收市後 nightClose！

            if hk_stats.get("oiIsProvisional"):
                out["hkexOiProvisional"] = True
                out["hkexOiProvisionalReason"] = hk_stats.get("oiUnverifiedReason")
                out["oi"] = None
                out["oiChg"] = None
                out["nextMonth"] = None
                out["nextMonthOi"] = None
                out["nextMonthOiChg"] = None
                out["nextMonthOiRatio"] = None
                out["combinedOi"] = None
                out["combinedOiChg"] = None
                sources_used.append(
                    f"HKEX官方日報({hk_stats['latestDate']}·臨時版僅採結算與成交，回補{hk_stats['volSampleDays']}日)"
                )
            else:
                out["hkexOiProvisional"] = False
                out["hkexOiProvisionalReason"] = None
                out["oi"] = latest_rec["oi"]
                out["oiChg"] = latest_rec["oiChg"]
                out["nextMonth"] = latest_rec.get("nextMonth")
                out["nextMonthOi"] = latest_rec.get("nextMonthOi")
                out["nextMonthOiChg"] = latest_rec.get("nextMonthOiChg")
                out["nextMonthOiRatio"] = latest_rec.get("nextMonthOiRatio")
                out["combinedOi"] = latest_rec.get("combinedOi")
                out["combinedOiChg"] = latest_rec.get("combinedOiChg")
                st_lbl = f"·{hk_stats['reportStatus']}" if hk_stats.get("reportStatus") else ""
                sources_used.append(
                    f"HKEX官方日報({hk_stats['latestDate']}{st_lbl}，回補{hk_stats['volSampleDays']}日)"
                )
        else:
            out["hkexIsStale"] = True
            out["settlement"] = None
            out["oi"] = None
            out["oiChg"] = None
            out["nextMonth"] = None
            out["nextMonthOi"] = None
            out["nextMonthOiChg"] = None
            out["nextMonthOiRatio"] = None
            out["combinedOi"] = None
            out["combinedOiChg"] = None
            sources_used.append(f"HKEX歷史基線({hk_stats['latestDate']}，當日未更新)")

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
# 港交所主流 ETF 代號區間及關鍵詞（用於 HKEX 十大活躍港股通精確識別 ETF，避免誤傷普通正股）
ETF_NAME_KEYWORDS = (
    "ETF", "TRACKER", "CSOP", "ISHARES", "CHINAAMC", "PREMIA", "GLOBAL X",
    "BOSERA", "E FUND", "SAMSUNG", "VALUE PARTNERS", "HANG SENG H", "HSCEI",
    "盈富", "南方", "華夏", "安碩", "恒生中國企業", "恒生科技", "三星", "博時", "易方達"
)


def is_hk_etf(code_str: str, name_str: str) -> bool:
    digits = re.sub(r"\D", "", str(code_str or ""))
    if digits:
        code = int(digits)
        # HKEX ETF 專屬號碼段：2800-2849, 3000-3199, 3400-3499, 9000-9199, 9800-9849, 82800-83199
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
    """
    解析 HKEX 官方每日 Stock Connect JS 數據檔 (data_tab_daily_YYYYMMDDe.js)。
    1. style==1：抽出 SSE Southbound 與 SZSE Southbound 總買入／總賣出（百萬港元）-> totalNetBil（億港元）
    2. style==2：抽出十大活躍港股通（滬／深分開統計、互不重疊），識別 ETF 並計算：
       - etfNetBil（十大活躍 ETF 合計淨買賣，億港元）
       - nonEtfNetBil = totalNetBil - etfNetBil（非 ETF 淨買賣，億港元）
       - effectiveNetBil = nonEtfNetBil * 1.0 + etfNetBil * 0.20（分解口徑有效淨流入，億港元）
    """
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
    top10_rows_total = 0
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
                # 十大活躍港股通：欄位順序通常為 [Rank, Stock Code, Stock Name, Buy Turnover(HKD), Sell Turnover(HKD), Total Turnover(HKD)]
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
                    top10_rows_total += parsed_rows_this_channel

        if buy_mil is not None and sell_mil is not None:
            net_bil = round((buy_mil - sell_mil) / 100.0, 2)  # 百萬港元 / 100 = 億港元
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
            "top10RowsParsed": top10_rows_total,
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
    """
    嚴格當日南向資金採集（V4.7 定版：支援非 ETF 100% + ETF 20% 分解口徑）：
    1. 首選 HKEX 官方當日 Stock Connect JS 檔 (港元口徑 + 十大活躍 ETF 分解)
    2. 次選 etnet 港股通額度 (人民幣口徑，嚴格要求日期 == trade_date，無 ETF 明細則標 etfBreakdownAvailable=False)
    3. 若只有舊日數據（date != trade_date），嚴禁寫入 totalNetBil，必須標為 stale 並記入未能核實。
    """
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
                "top10RowsParsed": parsed.get("top10RowsParsed", 0),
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

    if fut.get("dayClose") is not None: breakdown["futures_oi"] += 4
    if fut.get("settlement") is not None: breakdown["futures_oi"] += 4
    if fut.get("nightClose") is not None: breakdown["futures_oi"] += 4
    if (fut.get("dayClose") is not None or fut.get("settlement") is not None) and spot.get("close") is not None: breakdown["futures_oi"] += 4  # 結算價基差（標口徑）
    if fut.get("oi") is not None: breakdown["futures_oi"] += 4
    if fut.get("oiChg") is not None: breakdown["futures_oi"] += 4
    if fut.get("volume") is not None: breakdown["futures_oi"] += 3
    if fut.get("vol20Avg") is not None: breakdown["futures_oi"] += 3
    if fut.get("nextMonthOiRatio") is not None: breakdown["futures_oi"] += 4

    if cbbc_zones:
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
    """
    依確定性日曆規則偵測指數換馬日（絕不猜測新聞，僅標註明確制度性換馬日）：
    - 3/6/9/12 月第三個星期五：富時羅素 (FTSE) / 標普季度換馬日 ＋ 美股四巫日
    - 3/6/9/12 月第一個星期五：恒指公司 (HSI) 季度檢討換馬參考日
    - 2/5/8/11 月最後一個工作日：MSCI 季度／半年度指數換馬日
    """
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

    m, d, wd = dt.month, dt.day, dt.weekday()  # wd: 0=Mon ... 4=Fri

    # 1. 3/6/9/12 月第三個星期五（15~21 號之間嘅星期五）：FTSE / S&P 季度換馬 + 四巫日
    if m in (3, 6, 9, 12) and wd == 4 and 15 <= d <= 21:
        return {
            "isEventDay": True,
            "eventType": "index_rebalance",
            "eventLabel": "指數換馬日（富時／標普季度調整＋四巫日）",
            "note": "尾市競價成交與南向資金流受被動指數換倉顯著扭曲，不完全代表主動睇好／睇淡，僅作事件日扭曲標註（資金分改採非ETF 100%＋ETF 20% 分解口徑，絕不疊加乘 0.5 重複打折）。",
        }

    # 2. 3/6/9/12 月第一個星期五（1~7 號之間嘅星期五）：恒指季度檢討換馬
    if m in (3, 6, 9, 12) and wd == 4 and 1 <= d <= 7:
        return {
            "isEventDay": True,
            "eventType": "hsi_rebalance",
            "eventLabel": "恒指季度換馬參考日（首個星期五）",
            "note": "恒指／國指／科指季度成分股及權重調整生效前收市競價，成交與南向流易受換倉扭曲，僅作事件日扭曲標註（資金分採非ETF 100%＋ETF 20% 分解口徑，不疊加乘 0.5）。",
        }

    # 3. 2/5/8/11 月最後一個工作日：MSCI 換馬日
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



# ==========================================
# 八、V4.8 自動回測記分帳本引擎（三大維度＋四重防污染閘門）
# ==========================================
V43_FIXED_LADDERS = (21915.0, 22200.0, 23208.0, 23395.0, 23500.0, 23649.0)


def _bt_norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _bt_atr_reach_prob(dist: Optional[float], atr: Optional[float], days: int) -> Optional[float]:
    if dist is None or atr is None or atr <= 0:
        return None
    if dist <= 0:
        return 100.0
    raw = 2.0 * (1.0 - _bt_norm_cdf(dist / (atr * math.sqrt(days)))) * 100.0
    return max(0.1, min(85.0, raw))


def _bt_is_evening_final_cbbc(snap: Dict[str, Any]) -> Tuple[bool, str]:
    """
    口徑硬閘門（防 17:30 舊街貨污染）：
    1. cbbc.unitType == "futures_equivalent" 且有 zones
    2. cbbcDataDate == tradeDate
    3. 街貨更新時間或採集時間 >= 19:30 HKT（接受晚間 20:00 及 22:00 最終版；22:30 執行會覆蓋當日檔）
    """
    tdate = snap.get("tradeDate")
    cbbc = snap.get("cbbc") or {}
    zones = cbbc.get("zones") or []
    if not tdate or not zones:
        return False, "無街貨數據"
    if cbbc.get("unitType") != "futures_equivalent":
        return False, f"非對沖期指張數口徑 ({cbbc.get('unitType')})"
    cbbc_date = snap.get("cbbcDataDate")
    if cbbc_date != tdate:
        return False, f"街貨日期 ({cbbc_date}) ≠ 交易日 ({tdate})"

    for ts in (snap.get("cbbcUpdatedAt") or "", snap.get("collectedAt") or ""):
        m = re.search(r"(\d{4}-\d{2}-\d{2})\s+(\d{2}):(\d{2})", ts)
        if m:
            d_part, hh, mm = m.group(1), int(m.group(2)), int(m.group(3))
            if d_part > tdate:
                return True, "ok_nextday_final"
            if d_part == tdate and (hh * 60 + mm) >= (19 * 60 + 30):
                return True, "ok_evening_final"
    return False, "非晚間最終街貨（更新時間早於 19:30 HKT）"


def _bt_enrich_zones(snap: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """與前端 V4.7/V4.8 100% 同步嘅街貨機率與磁吸計算（基準封頂 85%、磁吸封頂 90%、細貨不加成）。"""
    spot = snap.get("spot") or {}
    ind = snap.get("indicators") or {}
    cbbc = snap.get("cbbc") or {}
    zones = cbbc.get("zones") or []
    close_px = spot.get("close")
    high_px = spot.get("high")
    low_px = spot.get("low")
    ema20 = ind.get("ema20")
    atr = ind.get("atr14")
    if close_px is None or atr is None or atr <= 0:
        return [], []

    active_bulls, active_bears = [], []
    for z in zones:
        ztype = z.get("type")
        lo, hi = z.get("low"), z.get("high")
        qty = z.get("qty")
        if ztype not in ("bull", "bear") or lo is None or hi is None or qty is None:
            continue
        if ztype == "bull" and low_px is not None and low_px <= hi:
            continue
        if ztype == "bear" and high_px is not None and high_px >= lo:
            continue
        if ztype == "bull":
            active_bulls.append(z)
        else:
            active_bears.append(z)

    trend_down = (close_px < ema20) if ema20 is not None else True

    def _calc_side(side_list: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        total_qty = sum(float(z["qty"]) for z in side_list)
        enriched = []
        for z in side_list:
            ztype = z["type"]
            lo, hi = int(z["low"]), int(z["high"])
            qty = float(z["qty"])
            chg = z.get("chg")
            share = round(qty / total_qty * 100.0, 1) if total_qty > 0 else 0.0
            near_edge = lo if ztype == "bear" else hi
            far_edge = hi if ztype == "bear" else lo
            dist_near = round(abs(near_edge - close_px), 2)

            p1 = _bt_atr_reach_prob(dist_near, atr, 1)
            p3 = _bt_atr_reach_prob(dist_near, atr, 3)
            p5 = _bt_atr_reach_prob(dist_near, atr, 5)

            adj_neighbors = [float(o["qty"]) for o in side_list if abs(int(o["low"]) - lo) == 100]
            neighbor_avg = (sum(adj_neighbors) / len(adj_neighbors)) if adj_neighbors else qty
            neighbor_ratio = round(qty / neighbor_avg, 2) if neighbor_avg > 0 else 1.0

            is_thin = (share < 5.0) or (qty < 150.0)
            if not is_thin:
                mult = 1.0 + min(0.14, (share / 100.0) * 0.35)
                if neighbor_ratio > 1.2:
                    mult += min(0.10, (neighbor_ratio - 1.0) * 0.12)
                if chg is not None and float(chg) > 0:
                    mult += min(0.10, (float(chg) / max(100.0, qty)) * 0.20)
                with_trend = (trend_down and ztype == "bull") or ((not trend_down) and ztype == "bear")
                mult += 0.04 if with_trend else -0.04
            else:
                mult = 0.96

            def _cap(v: Optional[float]) -> Optional[float]:
                return min(90.0, round(v * mult, 1)) if v is not None else None

            res_tags: List[str] = []
            if ema20 is not None and (lo - 50.0 <= ema20 <= hi + 50.0):
                res_tags.append("RES_EMA20")
            if any((lo - 50.0 <= lv <= hi + 50.0) for lv in V43_FIXED_LADDERS):
                res_tags.append("RES_LADDER")

            enriched.append({
                "type": ztype,
                "low": lo,
                "high": hi,
                "nearEdge": near_edge,
                "farEdge": far_edge,
                "qty": round(qty, 1),
                "chg": chg,
                "share": share,
                "distNear": dist_near,
                "isThinZone": is_thin,
                "p1Atr": round(p1, 1) if p1 is not None else None,
                "p3Atr": round(p3, 1) if p3 is not None else None,
                "p5Atr": round(p5, 1) if p5 is not None else None,
                "p1Magnet": _cap(p1),
                "p3Magnet": _cap(p3),
                "p5Magnet": _cap(p5),
                "resonance": res_tags,
            })

        top2_lows = {z["low"] for z in sorted(enriched, key=lambda x: x["qty"], reverse=True)[:2]}
        for z in enriched:
            z["isHeavy"] = (z["share"] >= 15.0) or (z["low"] in top2_lows)
        return enriched

    return _calc_side(active_bulls), _calc_side(active_bears)


def _bt_median(vals: List[float]) -> Optional[float]:
    if not vals:
        return None
    s = sorted(vals)
    n = len(s)
    mid = n // 2
    return round(s[mid] if n % 2 == 1 else (s[mid - 1] + s[mid]) / 2.0, 2)


def _bt_mean(vals: List[float]) -> Optional[float]:
    if not vals:
        return None
    return round(sum(vals) / len(vals), 2)


def _bt_summarize_subset(records: List[Dict[str, Any]]) -> Dict[str, Any]:
    def _calc_cal(horizon: str) -> Dict[str, Any]:
        hit_key = f"hit{horizon}"
        atr_key = f"p{horizon[0]}Atr"
        mag_key = f"p{horizon[0]}Magnet"
        obs = []
        for rec in records:
            for z in rec.get("allSettledZones", []):
                y = z.get(hit_key)
                pa = z.get(atr_key)
                pm = z.get(mag_key)
                if y is not None and pa is not None and pm is not None:
                    obs.append((pa / 100.0, pm / 100.0, 1.0 if y else 0.0))
        if not obs:
            return {"count": 0, "brierAtr": None, "brierMagnet": None, "deltaBrier": None, "buckets": []}
        b_atr = round(sum((a - y) ** 2 for a, _, y in obs) / len(obs), 4)
        b_mag = round(sum((m - y) ** 2 for _, m, y in obs) / len(obs), 4)

        bucket_defs = [("0–25%", 0.0, 0.25), ("25–50%", 0.25, 0.50), ("50–75%", 0.50, 0.75), ("75–90%", 0.75, 1.01)]
        buckets = []
        for label, lo_b, hi_b in bucket_defs:
            sub = [(a, m, y) for a, m, y in obs if lo_b <= m < hi_b]
            buckets.append({
                "range": label,
                "count": len(sub),
                "avgPredAtrPct": round(sum(a for a, _, _ in sub) / len(sub) * 100.0, 1) if sub else None,
                "avgPredMagnetPct": round(sum(m for _, m, _ in sub) / len(sub) * 100.0, 1) if sub else None,
                "actualHitPct": round(sum(y for _, _, y in sub) / len(sub) * 100.0, 1) if sub else None,
            })
        return {
            "count": len(obs),
            "brierAtr": b_atr,
            "brierMagnet": b_mag,
            "deltaBrier": round(b_mag - b_atr, 4),
            "buckets": buckets,
        }

    def _calc_duel(field_name: str) -> Dict[str, Any]:
        wins = losses = ties = unhit = pending = 0
        for rec in records:
            d = rec.get(field_name)
            if not d:
                continue
            oc = d.get("outcome5d")
            if oc == "win":
                wins += 1
            elif oc == "loss":
                losses += 1
            elif oc == "tie_same_day":
                ties += 1
            elif oc == "unhit":
                unhit += 1
            else:
                pending += 1
        decided = wins + losses
        return {
            "wins": wins,
            "losses": losses,
            "tiesSameDay": ties,
            "unhit": unhit,
            "pending": pending,
            "winRatePct": round(wins / decided * 100.0, 1) if decided > 0 else None,
        }

    def _init_res_grp() -> Dict[str, Any]:
        return {"touched": 0, "sweepAndRun": 0, "touchAndReject": 0, "chopAbsorb": 0, "pending": 0}

    res_plain = _init_res_grp()
    res_with = _init_res_grp()
    for rec in records:
        for z in rec.get("heavyZones", []):
            grp = res_with if z.get("resonance") else res_plain
            pt = z.get("postTouchType")
            if pt == "sweep_and_run":
                grp["touched"] += 1
                grp["sweepAndRun"] += 1
            elif pt == "touch_and_reject":
                grp["touched"] += 1
                grp["touchAndReject"] += 1
            elif pt == "chop_absorb":
                grp["touched"] += 1
                grp["chopAbsorb"] += 1
            elif pt == "pending":
                grp["pending"] += 1

    def _finalize_res(g: Dict[str, Any]) -> Dict[str, Any]:
        n = g["touched"]
        return {
            **g,
            "sweepAndRunPct": round(g["sweepAndRun"] / n * 100.0, 1) if n > 0 else None,
            "touchAndRejectPct": round(g["touchAndReject"] / n * 100.0, 1) if n > 0 else None,
            "chopAbsorbPct": round(g["chopAbsorb"] / n * 100.0, 1) if n > 0 else None,
        }

    def _calc_ratio_group(cond_fn) -> Dict[str, Any]:
        sub = [r for r in records if cond_fn(r)]
        d3 = [r["fwdRet"]["d3Pct"] for r in sub if r.get("fwdRet", {}).get("d3Pct") is not None]
        d5 = [r["fwdRet"]["d5Pct"] for r in sub if r.get("fwdRet", {}).get("d5Pct") is not None]
        sweeps = [r["heavySideSweep5d"] for r in sub if r.get("heavySideSweep5d") is not None]
        return {
            "days": len(sub),
            "settled5d": len(d5),
            "avgRet3dPct": _bt_mean(d3),
            "medRet3dPct": _bt_median(d3),
            "avgRet5dPct": _bt_mean(d5),
            "medRet5dPct": _bt_median(d5),
            "heavySideSweep5dPct": round(sum(1 for x in sweeps if x) / len(sweeps) * 100.0, 1) if sweeps else None,
        }

    def _is_bull70(r: Dict) -> bool:
        bp = (r.get("nearRatio") or {}).get("bullPct")
        return bp is not None and bp >= 70.0

    def _is_bull80(r: Dict) -> bool:
        bp = (r.get("nearRatio") or {}).get("bullPct")
        return bp is not None and bp >= 80.0

    def _is_balanced(r: Dict) -> bool:
        bp = (r.get("nearRatio") or {}).get("bullPct")
        return bp is not None and 35.0 <= bp <= 65.0

    def _is_bear70(r: Dict) -> bool:
        bp = (r.get("nearRatio") or {}).get("bullPct")
        return bp is not None and bp <= 30.0

    extreme_matrix = {
        "bull70Plus_all": _calc_ratio_group(_is_bull70),
        "bull70Plus_aboveEma20": _calc_ratio_group(lambda r: _is_bull70(r) and r.get("aboveEma20") is True),
        "bull70Plus_belowEma20": _calc_ratio_group(lambda r: _is_bull70(r) and r.get("aboveEma20") is False),
        "bull80Plus_all": _calc_ratio_group(_is_bull80),
        "balanced_all": _calc_ratio_group(_is_balanced),
        "bear70Plus_all": _calc_ratio_group(_is_bear70),
        "bear70Plus_aboveEma20": _calc_ratio_group(lambda r: _is_bear70(r) and r.get("aboveEma20") is True),
        "bear70Plus_belowEma20": _calc_ratio_group(lambda r: _is_bear70(r) and r.get("aboveEma20") is False),
    }

    return {
        "validDaysCount": len(records),
        "calibration1d": _calc_cal("1d"),
        "calibration3d": _calc_cal("3d"),
        "calibration5d": _calc_cal("5d"),
        "duelNearest5d": _calc_duel("duelNearest"),
        "duelMax5d": _calc_duel("duelMax"),
        "resonance": {
            "plain": _finalize_res(res_plain),
            "withEmaOrLadder": _finalize_res(res_with),
        },
        "extremeRatio": extreme_matrix,
    }


def build_backtest_ledger(data_dir: str = "data", updated_at: str = "") -> Dict[str, Any]:
    """掃描 data/YYYY-MM-DD.json 快照，自動對過去第 1／3／5 個交易日進行無未來函數對數。"""
    snapshots: Dict[str, Dict[str, Any]] = {}
    actual_ohlc: Dict[str, Dict[str, float]] = {}

    if os.path.isdir(data_dir):
        for fn in sorted(os.listdir(data_dir)):
            if not re.match(r"^\d{4}-\d{2}-\d{2}\.json$", fn):
                continue
            try:
                with open(os.path.join(data_dir, fn), "r", encoding="utf-8") as fh:
                    snap = json.load(fh)
                tdate = snap.get("tradeDate") or fn[:-5]
                snapshots[tdate] = snap
                for bar in snap.get("ohlcv") or []:
                    bd = bar.get("date")
                    if bd and None not in (bar.get("high"), bar.get("low"), bar.get("close")):
                        actual_ohlc[bd] = {
                            "open": float(bar.get("open", bar["close"])),
                            "high": float(bar["high"]),
                            "low": float(bar["low"]),
                            "close": float(bar["close"]),
                        }
                sp = snap.get("spot") or {}
                if None not in (sp.get("high"), sp.get("low"), sp.get("close")):
                    actual_ohlc[tdate] = {
                        "open": float(sp.get("open", sp["close"])),
                        "high": float(sp["high"]),
                        "low": float(sp["low"]),
                        "close": float(sp["close"]),
                    }
            except Exception:
                continue

    sorted_market_dates = sorted(actual_ohlc.keys())
    date_to_idx = {d: i for i, d in enumerate(sorted_market_dates)}
    snap_dates = sorted(snapshots.keys())

    near_chg_history: Dict[str, Tuple[float, float]] = {}
    records_full: List[Dict[str, Any]] = []
    skipped_log: List[Dict[str, str]] = []

    for tdate in snap_dates:
        snap = snapshots[tdate]
        valid_cbbc, reason = _bt_is_evening_final_cbbc(snap)
        if not valid_cbbc:
            skipped_log.append({"date": tdate, "reason": reason})
            continue
        if tdate not in date_to_idx:
            skipped_log.append({"date": tdate, "reason": "缺少當日現貨 OHLC"})
            continue

        bulls, bears = _bt_enrich_zones(snap)
        if not bulls or not bears:
            skipped_log.append({"date": tdate, "reason": "缺少有效未觸及牛熊區或 ATR14"})
            continue

        idx_t = date_to_idx[tdate]
        fwd_dates = sorted_market_dates[idx_t + 1 :]
        spot = snap["spot"]
        ind = snap.get("indicators") or {}
        close_px = float(spot["close"])
        ema20 = ind.get("ema20")
        atr14 = float(ind["atr14"])
        ev = snap.get("eventDay") or detect_event_day(tdate)
        is_event = bool(ev.get("isEventDay"))

        def _settle_zone(z: Dict[str, Any]) -> Dict[str, Any]:
            ztype, lo, hi = z["type"], z["low"], z["high"]

            def _hit_within(k: int) -> Optional[bool]:
                if len(fwd_dates) < k:
                    return None
                window = [actual_ohlc[d] for d in fwd_dates[:k]]
                if ztype == "bear":
                    return any(b["high"] >= lo for b in window)
                return any(b["low"] <= hi for b in window)

            def _sweep_within(k: int) -> Optional[bool]:
                if len(fwd_dates) < k:
                    return None
                window = [actual_ohlc[d] for d in fwd_dates[:k]]
                if ztype == "bear":
                    return any(b["high"] >= hi for b in window)
                return any(b["low"] <= lo for b in window)

            hit1 = _hit_within(1)
            hit3 = _hit_within(3)
            hit5 = _hit_within(5)
            sweep3 = _sweep_within(3)

            post_touch = "not_touched"
            first_touch_day = None
            if z.get("isHeavy"):
                for j, d_str in enumerate(fwd_dates[:5]):
                    bar = actual_ohlc[d_str]
                    if (ztype == "bear" and bar["high"] >= lo) or (ztype == "bull" and bar["low"] <= hi):
                        first_touch_day = j
                        break
                if first_touch_day is None:
                    post_touch = "pending" if len(fwd_dates) < 5 else "not_touched"
                else:
                    if len(fwd_dates) < first_touch_day + 3:
                        post_touch = "pending"
                    else:
                        seg = [actual_ohlc[d] for d in fwd_dates[first_touch_day : first_touch_day + 3]]
                        c_end = seg[-1]["close"]
                        if ztype == "bear":
                            max_h = max(b["high"] for b in seg)
                            crossed_far = max_h >= hi
                            held_far = c_end > hi
                            run_ext = max_h >= (hi + 0.5 * atr14)
                            if crossed_far and (held_far or (run_ext and c_end >= lo)):
                                post_touch = "sweep_and_run"
                            elif (not held_far) and (max_h - c_end) >= (0.5 * atr14):
                                post_touch = "touch_and_reject"
                            else:
                                post_touch = "chop_absorb"
                        else:
                            min_l = min(b["low"] for b in seg)
                            crossed_far = min_l <= lo
                            held_far = c_end < lo
                            run_ext = min_l <= (lo - 0.5 * atr14)
                            if crossed_far and (held_far or (run_ext and c_end <= hi)):
                                post_touch = "sweep_and_run"
                            elif (not held_far) and (c_end - min_l) >= (0.5 * atr14):
                                post_touch = "touch_and_reject"
                            else:
                                post_touch = "chop_absorb"

            return {
                **z,
                "hit1d": hit1,
                "hit3d": hit3,
                "hit5d": hit5,
                "sweep3d": sweep3,
                "postTouchType": post_touch,
            }

        settled_bulls = [_settle_zone(z) for z in bulls]
        settled_bears = [_settle_zone(z) for z in bears]
        all_settled = settled_bulls + settled_bears
        heavy_zones = [z for z in all_settled if z.get("isHeavy")]

        def _settle_duel(b_zone: Dict[str, Any], s_zone: Dict[str, Any]) -> Dict[str, Any]:
            favored = "bear" if (s_zone["p3Magnet"] or 0) >= (b_zone["p3Magnet"] or 0) else "bull"
            outcome = "pending"
            for d_str in fwd_dates[:5]:
                bar = actual_ohlc[d_str]
                bear_hit = bar["high"] >= s_zone["low"]
                bull_hit = bar["low"] <= b_zone["high"]
                if bear_hit and bull_hit:
                    outcome = "tie_same_day"
                    break
                if bear_hit:
                    outcome = "win" if favored == "bear" else "loss"
                    break
                if bull_hit:
                    outcome = "win" if favored == "bull" else "loss"
                    break
            else:
                if len(fwd_dates) >= 5:
                    outcome = "unhit"
            return {
                "favored": favored,
                "bearLow": s_zone["low"],
                "bullHigh": b_zone["high"],
                "bearP3": s_zone["p3Magnet"],
                "bullP3": b_zone["p3Magnet"],
                "outcome5d": outcome,
            }

        nearest_bull = min(settled_bulls, key=lambda z: z["distNear"])
        nearest_bear = min(settled_bears, key=lambda z: z["distNear"])
        max_bull = max(settled_bulls, key=lambda z: z["qty"])
        max_bear = max(settled_bears, key=lambda z: z["qty"])

        duel_nearest = _settle_duel(nearest_bull, nearest_bear)
        duel_max = _settle_duel(max_bull, max_bear)

        near_bulls = [z for z in settled_bulls if z["distNear"] <= 1000.0]
        near_bears = [z for z in settled_bears if z["distNear"] <= 1000.0]
        nb_qty = round(sum(z["qty"] for z in near_bulls), 1)
        ns_qty = round(sum(z["qty"] for z in near_bears), 1)
        near_total = nb_qty + ns_qty
        bull_pct = round(nb_qty / near_total * 100.0, 1) if near_total > 0 else None
        bear_pct = round(ns_qty / near_total * 100.0, 1) if near_total > 0 else None

        nb_chg = round(sum(float(z["chg"]) for z in near_bulls if z.get("chg") is not None), 1)
        ns_chg = round(sum(float(z["chg"]) for z in near_bears if z.get("chg") is not None), 1)
        near_chg_history[tdate] = (nb_chg, ns_chg)
        recent_3 = [d for d in snap_dates if d <= tdate][-3:]
        net_add_3d_bull = round(sum(near_chg_history[d][0] for d in recent_3 if d in near_chg_history), 1)
        net_add_3d_bear = round(sum(near_chg_history[d][1] for d in recent_3 if d in near_chg_history), 1)

        heavy_side_sweep_5d = None
        if bull_pct is not None and len(fwd_dates) >= 5:
            if bull_pct >= 70.0:
                top2_near_bull = sorted(near_bulls, key=lambda z: z["distNear"])[:2]
                heavy_side_sweep_5d = any(z["hit5d"] for z in top2_near_bull) if top2_near_bull else None
            elif bull_pct <= 30.0:
                top2_near_bear = sorted(near_bears, key=lambda z: z["distNear"])[:2]
                heavy_side_sweep_5d = any(z["hit5d"] for z in top2_near_bear) if top2_near_bear else None

        def _fwd_ret(k: int) -> Optional[float]:
            if len(fwd_dates) < k:
                return None
            c_k = actual_ohlc[fwd_dates[k - 1]]["close"]
            return round((c_k - close_px) / close_px * 100.0, 2)

        records_full.append({
            "date": tdate,
            "isEventDay": is_event,
            "eventLabel": ev.get("eventLabel"),
            "cbbcUpdatedAt": snap.get("cbbcUpdatedAt"),
            "spotClose": close_px,
            "ema20": ema20,
            "aboveEma20": (close_px > ema20) if ema20 is not None else None,
            "atr14": atr14,
            "nearRatio": {
                "windowPts": 1000,
                "bullQty": nb_qty,
                "bearQty": ns_qty,
                "bullPct": bull_pct,
                "bearPct": bear_pct,
                "netAdd3dBull": net_add_3d_bull,
                "netAdd3dBear": net_add_3d_bear,
            },
            "duelNearest": duel_nearest,
            "duelMax": duel_max,
            "heavySideSweep5d": heavy_side_sweep_5d,
            "fwdRet": {"d1Pct": _fwd_ret(1), "d3Pct": _fwd_ret(3), "d5Pct": _fwd_ret(5)},
            "heavyZones": heavy_zones,
            "allSettledZones": all_settled,
        })

    ex_event_records = [r for r in records_full if not r["isEventDay"]]
    t1_days = sum(1 for r in records_full if r["fwdRet"]["d1Pct"] is not None)
    t3_days = sum(1 for r in records_full if r["fwdRet"]["d3Pct"] is not None)
    t5_days = sum(1 for r in records_full if r["fwdRet"]["d5Pct"] is not None)
    unlocked = t5_days >= 20

    compact_records = []
    for r in reversed(records_full):
        compact_records.append({
            "date": r["date"],
            "isEventDay": r["isEventDay"],
            "cbbcUpdatedAt": r["cbbcUpdatedAt"],
            "spotClose": r["spotClose"],
            "ema20": r["ema20"],
            "aboveEma20": r["aboveEma20"],
            "atr14": r["atr14"],
            "nearRatio": r["nearRatio"],
            "duelNearest": r["duelNearest"],
            "duelMax": r["duelMax"],
            "heavySideSweep5d": r["heavySideSweep5d"],
            "fwdRet": r["fwdRet"],
            "trackedHeavyZones": [
                {
                    "type": z["type"],
                    "low": z["low"],
                    "high": z["high"],
                    "qty": z["qty"],
                    "share": z["share"],
                    "p3Atr": z["p3Atr"],
                    "p3Magnet": z["p3Magnet"],
                    "resonance": z["resonance"],
                    "hit1d": z["hit1d"],
                    "hit3d": z["hit3d"],
                    "hit5d": z["hit5d"],
                    "postTouchType": z["postTouchType"],
                }
                for z in r["heavyZones"]
            ],
        })

    ledger = {
        "schemaVersion": "V4.8-Backtest",
        "updatedAt": updated_at,
        "minDaysRequired": 20,
        "totalSnapshotsScanned": len(snap_dates),
        "validSnapshotsCount": len(records_full),
        "validSettledDays": {"t1": t1_days, "t3": t3_days, "t5": t5_days},
        "unlocked": unlocked,
        "summary": {
            "allDays": _bt_summarize_subset(records_full),
            "exEventDays": _bt_summarize_subset(ex_event_records),
        },
        "skippedSnapshots": skipped_log[-20:],
        "records": compact_records,
    }

    os.makedirs(data_dir, exist_ok=True)
    with open(os.path.join(data_dir, "backtest_ledger.json"), "w", encoding="utf-8") as f:
        json.dump(ledger, f, ensure_ascii=False, indent=2)
    return ledger



def merge_same_day_fields(
    trade_date: str,
    futures: Dict[str, Any],
    breadth: Dict[str, Any],
    southbound: Dict[str, Any],
    cbbc_zones: Optional[List[Dict[str, Any]]],
    cbbc_meta: Dict[str, Any],
    data_dir: str = "data",
) -> Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any], Optional[List[Dict[str, Any]]], Dict[str, Any], List[str]]:
    """
    V4.8.1 同日缺口合併 (Same-Day Merge-on-Null)：
    解決 17:30/20:00（etnet 有市寬與期指日市、HKEX 未出日報）與
    22:30/00:50（HKEX 已出結算/OI、BOCI 已出終版街貨、但 etnet 深夜維護抓唔到）互相洗走數據嘅問題。
    嚴格只限「同一 tradeDate」內合併，絕不混入跨日舊數據！
    """
    merged_notes: List[str] = []
    same_day_path = os.path.join(data_dir, f"{trade_date}.json")
    if not os.path.exists(same_day_path):
        return futures, breadth, southbound, cbbc_zones, cbbc_meta, merged_notes

    try:
        with open(same_day_path, "r", encoding="utf-8") as fh:
            old = json.load(fh)
    except Exception:
        return futures, breadth, southbound, cbbc_zones, cbbc_meta, merged_notes

    if old.get("tradeDate") != trade_date:
        return futures, breadth, southbound, cbbc_zones, cbbc_meta, merged_notes

    # 1. 期貨同日缺口保留（例如保留 20:04 嘅 etnet dayClose；嚴格防範舊版污染 t1Close／臨時版 OI 回流）
    old_fut = old.get("futures") or {}
    old_fut_src = old_fut.get("source") or ""
    old_ver = str(old.get("schemaVersion") or "")
    fut_preserved = []
    for k in ("dayClose", "noi"):
        if futures.get(k) is None and old_fut.get(k) is not None:
            futures[k] = old_fut[k]
            fut_preserved.append(k)
    # nightClose 只喺舊檔明確來自 etnet 夜市（或本身已係 V4.8.2+ 純淨口徑）時先准保留，絕不繼承 V4.8.1 嘅 HKEX t1Close
    if futures.get("nightClose") is None and old_fut.get("nightClose") is not None:
        if ("etnet期指(夜市)" in old_fut_src) or (old_ver >= "V4.8.2"):
            futures["nightClose"] = old_fut["nightClose"]
            fut_preserved.append("nightClose")
    # 若新一次 HKEX 短暫滯後，但同日舊檔已有當日 HKEX 確認值，僅保留已核實項目（OI 必須為 Final 終版先准保留）
    if futures.get("hkexIsStale") and (not old_fut.get("hkexIsStale")) and old_fut.get("hkexReportDate") == trade_date:
        safe_keys = ["settlement", "frontMonth", "volume", "hkexReportDate", "hkexReportStatus"]
        if (not old_fut.get("hkexOiProvisional")) and old_fut.get("hkexReportStatus") == "Final":
            safe_keys.extend(["oi", "oiChg", "nextMonth", "nextMonthOi", "nextMonthOiChg", "nextMonthOiRatio", "combinedOi", "combinedOiChg"])
        for k in safe_keys:
            if futures.get(k) is None and old_fut.get(k) is not None:
                futures[k] = old_fut[k]
                fut_preserved.append(k)
        futures["hkexIsStale"] = False
    if fut_preserved:
        old_src = old_fut.get("source") or "同日早段快照"
        if old_src not in (futures.get("source") or ""):
            futures["source"] = f"{futures.get('source') or ''} + 同日保留({','.join(fut_preserved)})".lstrip(" +")
        merged_notes.append(f"futures:{','.join(fut_preserved)}")

    # 2. 市寬同日缺口保留（例如保留 20:04 嘅 etnet 升跌家數）
    old_br = old.get("breadth") or {}
    if breadth.get("up") is None and old_br.get("up") is not None:
        breadth = dict(old_br)
        breadth["source"] = f"{old_br.get('source', 'etnet')}（同日早段保留）"
        merged_notes.append("breadth")

    # 3. 南向資金同日缺口保留（僅限日期嚴格等於 trade_date 且非 stale）
    old_sb = old.get("southbound") or {}
    if (southbound.get("totalNetBil") is None or southbound.get("isStale")) and (
        old_sb.get("totalNetBil") is not None and (not old_sb.get("isStale")) and old_sb.get("date") == trade_date
    ):
        southbound = dict(old_sb)
        merged_notes.append("southbound")

    # 4. 街貨同日缺口保留（新抓失敗或降級萬股，而同日已有對沖期指張數時保留）
    old_cbbc = old.get("cbbc") or {}
    old_zones = old_cbbc.get("zones") or []
    old_is_feq = old_cbbc.get("unitType") == "futures_equivalent"
    new_is_feq = cbbc_meta.get("unitType") == "futures_equivalent"
    if old_zones and old.get("cbbcDataDate") == trade_date and ((not cbbc_zones) or (old_is_feq and not new_is_feq)):
        cbbc_zones = old_zones
        cbbc_meta = {
            "source": f"{old_cbbc.get('source', '同日街貨')}（同日保留）",
            "unitType": old_cbbc.get("unitType", "futures_equivalent"),
            "unitLabel": old_cbbc.get("unitLabel", "張(對沖期指)"),
            "hasDailyChg": bool(old_cbbc.get("hasDailyChg")),
            "updatedAt": old.get("cbbcUpdatedAt"),
            "dataDate": old.get("cbbcDataDate"),
        }
        merged_notes.append("cbbc")

    return futures, breadth, southbound, cbbc_zones, cbbc_meta, merged_notes


def main() -> None:
    now_hkt = datetime.now(HKT)
    today_hkt = now_hkt.strftime("%Y-%m-%d")
    collected_at = now_hkt.strftime("%Y-%m-%d %H:%M HKT")
    unverified: List[Dict[str, Any]] = []

    ohlcv, hsi_source, hsi_tried = fetch_hsi_ohlcv("data", today_hkt)
    spot_by_date: Dict[str, float] = {}
    if not ohlcv:
        unverified.append({"item": "恒生指數日線 OHLCV", "tried": hsi_tried, "reason": "未能核實"})
        trade_date = today_hkt
        spot = {"open": None, "high": None, "low": None, "close": None, "prevClose": None, "source": "未能核實"}
        indicators = {"ema20": None, "macdHist": None, "rsi14": None, "atr14": None}
    else:
        for row in ohlcv:
            spot_by_date[row["date"]] = row["close"]
        latest = ohlcv[-1]
        prev = ohlcv[-2] if len(ohlcv) >= 2 else latest
        trade_date = latest["date"]
        spot = {
            "open": latest["open"], "high": latest["high"], "low": latest["low"],
            "close": latest["close"], "prevClose": prev["close"], "source": hsi_source,
        }
        indicators = calc_indicators(ohlcv)

    futures, fut_tried = fetch_futures_combined(trade_date, spot_by_date)
    cbbc_zones, cbbc_meta, cbbc_tried = fetch_cbbc_zones(spot.get("close"))
    breadth, breadth_tried = fetch_breadth_etnet()
    southbound, sb_tried = fetch_southbound_strict(trade_date)

    # V4.8.1 同日缺口合併：合併當日早段已核實欄位（如 etnet 市寬/日市期指）與晚間最終欄位（HKEX OI/BOCI 街貨）
    futures, breadth, southbound, cbbc_zones, cbbc_meta, merged_notes = merge_same_day_fields(
        trade_date, futures, breadth, southbound, cbbc_zones, cbbc_meta, "data"
    )

    # 合併後再統一檢查真正嘅未能核實項目
    if futures["dayClose"] is None:
        unverified.append({"item": "當月恒指期貨日市收市價", "tried": fut_tried[:2], "reason": "未能核實"})
    if futures.get("hkexIsStale"):
        unverified.append({
            "item": f"當日 HKEX 期指日報 ({trade_date})",
            "tried": fut_tried,
            "reason": f"HKEX 日報尚未更新至 {trade_date} (最新僅有 {futures.get('hkexReportDate')})，已保留歷史均量／基差基線並清空當日結算/OI/增減",
        })
    if futures["settlement"] is None:
        unverified.append({"item": "當月期指結算價", "tried": fut_tried, "reason": "未能核實"})
    if futures["nightClose"] is None:
        unverified.append({
            "item": "夜期收市價（當晚收市後口徑）",
            "tried": fut_tried[:1],
            "reason": "etnet 夜期未能核實（V4.8.2 已嚴禁以 HKEX 日報 T+1 上晚收市價冒充當晚夜期）",
        })
    if futures.get("hkexOiProvisional"):
        unverified.append({
            "item": f"當月期指未平倉量 (OI)、單日增減及轉倉比例 ({trade_date})",
            "tried": fut_tried,
            "reason": futures.get("hkexOiProvisionalReason") or "HKEX 日報為臨時版或 OI 與上日重複，已清空 OI 防污染",
        })
    elif futures["oi"] is None or futures["oiChg"] is None:
        unverified.append({"item": "當月期指未平倉量 (OI) 或單日增減", "tried": fut_tried, "reason": "部分未能核實"})
    if futures["vol20Avg"] is None:
        unverified.append({"item": "期指 20 日均量", "tried": ["HKEX 官方日報回補"], "reason": "歷史樣本不足 5 日，未能核實"})

    if not cbbc_zones:
        unverified.append({"item": "牛熊證 100 點區間街貨分佈", "tried": cbbc_tried, "reason": "未能核實（可於分頁⑦貼上）"})
    elif cbbc_meta.get("unitType") != "futures_equivalent":
        unverified.append({"item": "牛熊證對沖期指張數口徑及當日增減", "tried": cbbc_tried, "reason": "BOCI 與 UBS 均受限，已降級為 etnet 萬股聚合"})

    if breadth["up"] is None:
        unverified.append({"item": "港股市寬（升跌家數）", "tried": breadth_tried, "reason": "未能核實"})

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
        "schemaVersion": "V4.8.3",
        "eventDay": event_day,
        "mode": "github_auto",
        "tradeDate": trade_date,
        "collectedAt": collected_at,
        "cbbcDataDate": cbbc_meta.get("dataDate") or (trade_date if cbbc_zones else None),
        "cbbcUpdatedAt": cbbc_meta.get("updatedAt") or (collected_at if cbbc_zones else None),
        "sameDayMergedFields": merged_notes,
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
            "zones": cbbc_zones or [],
        },
        "unverified": unverified,
    }

    os.makedirs("data", exist_ok=True)
    with open(f"data/{trade_date}.json", "w", encoding="utf-8") as f:
        json.dump(snapshot, f, ensure_ascii=False, indent=2)

    # V4.8.1 防時間倒流閘門：絕唔容許舊交易日覆蓋 data/latest.json
    max_saved_date = get_max_existing_trade_date("data", today_hkt)
    if max_saved_date is None or trade_date >= max_saved_date:
        with open("data/latest.json", "w", encoding="utf-8") as f:
            json.dump(snapshot, f, ensure_ascii=False, indent=2)
    else:
        print(f"[V4.8.3 防倒退警告] 本次抓到 {trade_date} < 已保存最新交易日 {max_saved_date}，拒絕覆蓋 data/latest.json！")

    dates = sorted(
        [fn[:-5] for fn in os.listdir("data") if re.match(r"^\d{4}-\d{2}-\d{2}\.json$", fn)],
        reverse=True,
    )
    with open("data/index.json", "w", encoding="utf-8") as f:
        json.dump({"updatedAt": collected_at, "dates": dates}, f, ensure_ascii=False, indent=2)

    ledger = build_backtest_ledger("data", collected_at)

    print(
        f"[V4.8.3 Collector] 完成：{trade_date} | 現貨={spot['close']} ({hsi_source}) "
        f"| 期指日市={futures['dayClose']} | 結算={futures['settlement']} | OI={futures['oi']}({futures['oiChg']}) "
        f"| 兩月合計OI={futures['combinedOi']}({futures['combinedOiChg']}) | 下月比={futures['nextMonthOiRatio']}% "
        f"| 市寬={breadth['up']}/{breadth['down']} | 同日合併={merged_notes} "
        f"| 誠實完整度 {completeness['verified']}/88 | 未能核實={len(unverified)}項 "
        f"| 回測帳本 T+5 已結算 {ledger['validSettledDays']['t5']}/20 日"
    )


if __name__ == "__main__":
    main()
