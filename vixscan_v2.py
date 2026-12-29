import csv
import json
import math
import os
import sys
import time
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests
import yfinance as yf

# ================= 設定區 =================
ATTACK_LIST = [
    "NVDA", "MU", "META", "TSLA",
    "AMD", "AVGO", "PLTR", "NFLX", "COIN", "MSTR",
    "TSM", "ORCL", "MRVL", "INTC", "SNDK", "HOOD", "BABA",
]  # 高波動 AI / 半導體 / 成長 / 加密進攻組
DEFENSE_LIST = [
    "AAPL", "AMZN", "JPM", "WMT",
    "MSFT", "GOOGL", "BAC", "XOM", "LLY", "COST",
    "PFE", "F", "NOK",
]  # 壓艙石 / 板塊防守輪動組
ETF_LIST = [
    "SPY", "QQQ", "IWM", "GLD", "XLF",
]  # 主流大市與商品／板塊 ETF 期權組
WATCHLIST = ATTACK_LIST + DEFENSE_LIST + ETF_LIST

WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL", "")
FORCE_MODE = os.getenv("FORCE_MODE", "").upper()   # 手動測試可設 "EOD" 或 "INTRADAY"

ET = ZoneInfo("America/New_York")
HKT = ZoneInfo("Asia/Hong_Kong")

STATE_FILE = Path("state.json")
IV_HIST_FILE = Path("iv_history.json")
LOG_CSV_FILE = Path("vixscan_log.csv")

# 期權單一 Strike 機構掃貨門檻
MIN_STRIKE_VOL = 1000
MIN_STRIKE_VOL_OI = 2.0
MIN_NOTIONAL_USD = 250_000   # Volume * Mid * 100 >= $250k
MIN_MID_PRICE = 0.20


# ================= 1. 時間閘口（自動適配冬夏令） =================
def determine_run_mode() -> str:
    if FORCE_MODE in ("EOD", "INTRADAY"):
        return FORCE_MODE

    now_et = datetime.now(ET)
    if now_et.weekday() >= 5:
        return "SKIP"

    hhmm = now_et.hour * 100 + now_et.minute
    if 1525 <= hhmm <= 1558:
        return "EOD"
    if 945 <= hhmm < 1525:
        return "INTRADAY"
    return "SKIP"


# ================= 2. 狀態檔與歷史紀錄 =================
def load_json(path: Path, default: dict) -> dict:
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return default


def save_json(path: Path, data: dict):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def append_csv_log(row: dict):
    """以 date 去重寫入回測日誌：若同日已存在則覆寫，避免重跑或休市日產生重複列。"""
    fieldnames = list(row.keys())
    rows = []
    replaced = False

    if LOG_CSV_FILE.exists():
        with LOG_CSV_FILE.open("r", newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for existing in reader:
                if existing.get("date") == row["date"]:
                    if not replaced:
                        rows.append({k: row.get(k, "") for k in fieldnames})
                        replaced = True
                elif existing.get("date"):
                    rows.append({k: existing.get(k, "") for k in fieldnames})

    if not replaced:
        rows.append({k: row.get(k, "") for k in fieldnames})

    with LOG_CSV_FILE.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


# ================= 3. 數學與 BSM Midpoint IV =================
def norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


def bsm_price_vega(S: float, K: float, T: float, r: float, sigma: float, opt_type: str):
    sqrt_T = math.sqrt(T)
    d1 = (math.log(S / K) + (r + 0.5 * sigma * sigma) * T) / (sigma * sqrt_T)
    d2 = d1 - sigma * sqrt_T
    if opt_type == "call":
        price = S * norm_cdf(d1) - K * math.exp(-r * T) * norm_cdf(d2)
    else:
        price = K * math.exp(-r * T) * norm_cdf(-d2) - S * norm_cdf(-d1)
    vega = S * norm_pdf(d1) * sqrt_T
    return price, vega


def calc_bsm_iv(price: float, S: float, K: float, T: float, r: float = 0.045, opt_type: str = "call") -> float | None:
    if price <= 0 or S <= 0 or K <= 0 or T <= 0:
        return None
    intrinsic = max(0.0, S - K) if opt_type == "call" else max(0.0, K - S)
    if price <= intrinsic * 1.001:
        return None

    sigma = 0.35
    for _ in range(30):
        est, vega = bsm_price_vega(S, K, T, r, sigma, opt_type)
        diff = est - price
        if abs(diff) < 1e-4:
            return sigma if 0.05 <= sigma <= 2.5 else None
        if vega < 1e-6:
            break
        sigma -= diff / vega
        sigma = max(0.01, min(sigma, 3.0))
    return None


def calc_rsi(series: pd.Series, period: int = 14) -> float:
    delta = series.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = gain.ewm(alpha=1 / period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1 / period, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    return float((100 - (100 / (1 + rs))).iloc[-1])


def calc_hv30(close: pd.Series) -> float:
    log_ret = np.log(close / close.shift(1)).dropna()
    if len(log_ret) < 30:
        return np.nan
    return float(log_ret.tail(30).std() * np.sqrt(252))


# ================= 4. 大市 4 維正交評分與背馳 =================
def fetch_close(ticker: str, period: str = "1y") -> pd.Series:
    df = yf.Ticker(ticker).history(period=period, auto_adjust=True)
    if df.empty:
        raise ValueError(f"{ticker} 無數據")
    s = df["Close"].copy()
    s.index = pd.to_datetime(s.index).tz_localize(None).normalize()
    return s.rename(ticker)


def analyze_macro(state: dict) -> dict:
    tickers = ["^VIX", "^VIX3M", "^VXN", "^TNX", "SPY", "QQQ", "HYG", "IEF", "RSP"]
    series_list = [fetch_close(t, "1y") for t in tickers]

    # 嚴格 Inner Join 對齊交易日，避免跨日錯位
    df = pd.concat(series_list, axis=1, join="inner").dropna()
    if len(df) < 6:
        raise ValueError(f"對齊後交易日不足 6 日（僅 {len(df)} 日）")

    latest_dt = df.index[-1]
    today_et = datetime.now(ET).date()
    is_lagged = latest_dt.date() < today_et

    vix = df["^VIX"]
    vix3m = df["^VIX3M"]
    vxn = df["^VXN"]
    spy = df["SPY"]
    qqq = df["QQQ"]
    hyg_ief = df["HYG"] / df["IEF"]
    rsp_spy = df["RSP"] / df["SPY"]

    vix_now = float(vix.iloc[-1])
    vix_1d = float((vix.iloc[-1] / vix.iloc[-2] - 1) * 100)
    vix_5d = float((vix.iloc[-1] / vix.iloc[-6] - 1) * 100)
    vix_ma5 = float(vix.tail(5).mean())
    vix_ratio = float(vix_now / vix3m.iloc[-1])

    vxn_now = float(vxn.iloc[-1])
    vxn_1d = float((vxn.iloc[-1] / vxn.iloc[-2] - 1) * 100)

    tnx_raw = float(df["^TNX"].iloc[-1])
    tnx_yield = tnx_raw / 10.0 if tnx_raw > 20 else tnx_raw

    spy_1d = float((spy.iloc[-1] / spy.iloc[-2] - 1) * 100)
    spy_rsi = calc_rsi(spy, 14)
    qqq_1d = float((qqq.iloc[-1] / qqq.iloc[-2] - 1) * 100)
    qqq_rsi = calc_rsi(qqq, 14)

    # --- 4 維正交評分 (0~100，<=20 極端超賣，>65 偏熱忌追) ---
    vix_252_pct = float((vix.tail(252) < vix_now).mean() * 100)
    vix_60_pct = float((vix.tail(60) < vix_now).mean() * 100)
    vix_inv_score = 100.0 - vix_252_pct
    term_score = float(np.clip((1.15 - vix_ratio) / 0.30 * 100.0, 0.0, 100.0))
    vol_component = 0.5 * vix_inv_score + 0.5 * term_score

    mom_component = float(np.clip(qqq_rsi, 0.0, 100.0))
    credit_component = float((hyg_ief.tail(60) < hyg_ief.iloc[-1]).mean() * 100)
    breadth_component = float((rsp_spy.tail(60) < rsp_spy.iloc[-1]).mean() * 100)

    score = round(
        0.30 * vol_component
        + 0.20 * mom_component
        + 0.25 * credit_component
        + 0.25 * breadth_component,
        1,
    )

    # 原版 40/35/25 參考分（方便對照）
    orig_score = round(0.40 * vix_inv_score + 0.35 * mom_component + 0.25 * term_score, 1)

    # 評分區間
    if score <= 20:
        regime, color, score_level = "🟢【極端超賣 <=20】重點狙擊區", 0x2ECC71, 3
    elif score <= 35:
        regime, color, score_level = "🟡【偏弱觀察 20-35】開始留意拐點", 0xF1C40F, 2
    elif score <= 65:
        regime, color, score_level = "⚪【隨機震盪 35-65】建議收手觀望", 0x95A5A6, 0
    else:
        regime, color, score_level = "🔴【偏熱超買 >65】忌高追／宜保護", 0xE74C3C, 1

    # VIX 預警級別（加入牛市回調倒掛級別）
    if vix_5d >= 100 or (vix_now >= 40 and vix_5d >= 50):
        vix_sig, vix_level = "🔥 最高級別（罕見極端恐慌）", 3
    elif vix_now >= 30 and vix_5d >= 35:
        vix_sig, vix_level = "⚠️ 次級預警（恐慌升溫）", 2
    elif (vix_now >= 22 and vix_ratio > 1.0) or (vix_now >= 22 and vix_5d >= 25):
        vix_sig, vix_level = "🟠 回調警戒（VIX 倒掛／急升）", 1
    else:
        vix_sig, vix_level = "⚪ 正常", 0

    # 背馳檢查（含 Spot-Up/Vol-Up 與 低波急跌）
    lag_tag = " [滯後]" if is_lagged else ""

    def check_div(idx_name, idx_chg, vol_name, vol_chg):
        if idx_chg >= 1.0 and vol_chg <= -3.5:
            return f"✅ 真彈確認 — {idx_name} `{idx_chg:+.2f}%` vs {vol_name} `{vol_chg:+.2f}%`{lag_tag}", "TRUE_BOUNCE"
        if idx_chg >= 1.0 and vol_chg >= 2.0:
            return f"⚡【Spot-Up/Vol-Up】{idx_name} `{idx_chg:+.2f}%` 與 {vol_name} `{vol_chg:+.2f}%` 齊升（追高／Gamma 擠壓）{lag_tag}", "SPOT_VOL_UP"
        if idx_chg >= 0.4 and vol_chg >= 0.0:
            return f"🚨【背馳警告】{idx_name} `{idx_chg:+.2f}%` 但 {vol_name} `{vol_chg:+.2f}%`（疑似假彈，忌追）{lag_tag}", "FAKE_BOUNCE"
        if idx_chg <= -1.0 and vol_chg < 2.0:
            return f"🔍【低波急跌】{idx_name} `{idx_chg:+.2f}%` 但 {vol_name} 冷淡 `{vol_chg:+.2f}%`（恐慌未出清，防陰跌）{lag_tag}", "LOW_VOL_DROP"
        return f"⚪ 正常 — {idx_name} `{idx_chg:+.2f}%` vs {vol_name} `{vol_chg:+.2f}%`{lag_tag}", "NORMAL"

    mkt_div, mkt_code = check_div("SPY", spy_1d, "VIX", vix_1d)
    tech_div, tech_code = check_div("QQQ", qqq_1d, "VXN", vxn_1d)

    # 兩段式 3 日上膛狀態機（解決 T 日恐慌 vs T+1 真彈時間差）
    today_str = latest_dt.strftime("%Y-%m-%d")
    armed_dates = [d for d in state.get("armed_dates", []) if (latest_dt.date() - date.fromisoformat(d)).days <= 4]
    if score <= 25 or vix_level >= 1:
        if today_str not in armed_dates:
            armed_dates.append(today_str)

    is_armed = len(armed_dates) > 0
    vix_turning = vix_now < vix_ma5 or (vix_ratio < 0.98 and vix_1d <= -3.5)
    stage2_trigger = is_armed and (mkt_code == "TRUE_BOUNCE" or tech_code == "TRUE_BOUNCE") and vix_turning

    if stage2_trigger:
        setup_msg = "🎯 **【Stage 2 扣扳機】恐慌窗口內出現真彈＋VIX 拐點！**（若 IV 仍高，優先考慮 Short Put / Credit Spread / 正股，忌盲追貴價短 Call）"
    elif is_armed:
        setup_msg = f"⏳ **【Stage 1 上膛警戒】**近 3 日曾觸發恐慌（{', '.join(armed_dates[-2:])}），等 VIX 跌穿 5MA (`{vix_ma5:.2f}`) 或真彈確認。"
    else:
        setup_msg = "⚪ 未進入極端上膛區。"

    return {
        "asof": today_str,
        "score": score,
        "orig_score": orig_score,
        "score_level": score_level,
        "regime": regime,
        "color": color,
        "vix_now": vix_now,
        "vix_1d": vix_1d,
        "vix_5d": vix_5d,
        "vix_ratio": vix_ratio,
        "vix_252_pct": vix_252_pct,
        "vix_60_pct": vix_60_pct,
        "vix_sig": vix_sig,
        "vix_level": vix_level,
        "vxn_now": vxn_now,
        "tnx_yield": tnx_yield,
        "spy_1d": spy_1d,
        "spy_rsi": spy_rsi,
        "qqq_1d": qqq_1d,
        "qqq_rsi": qqq_rsi,
        "credit_pct": credit_component,
        "breadth_pct": breadth_component,
        "mkt_div": mkt_div,
        "tech_div": tech_div,
        "armed_dates": armed_dates,
        "stage2_trigger": stage2_trigger,
        "setup_msg": setup_msg,
    }


# ================= 5. 期權掃描（月結優先＋單一 Strike 金額過濾＋BSM IV＋業績） =================
def is_third_friday(d: date) -> bool:
    return d.weekday() == 4 and 15 <= d.day <= 21


def pick_monthly_expiry(expiries: tuple[str, ...]) -> tuple[str | None, int]:
    if not expiries:
        return None, 0
    today = datetime.now(ET).date()
    parsed = [(exp, (date.fromisoformat(exp) - today).days) for exp in expiries]

    # 1. 優先 14–50 DTE 嘅月結 OPEX
    for exp, dte in parsed:
        if 14 <= dte <= 50 and is_third_friday(date.fromisoformat(exp)):
            return exp, dte
    # 2. 退而求其次揀 10–45 DTE
    for exp, dte in parsed:
        if 10 <= dte <= 45:
            return exp, dte
    return parsed[0]


def get_earnings_days(tk: yf.Ticker) -> int | None:
    try:
        cal = tk.calendar
        if not cal:
            return None
        ed = None
        if isinstance(cal, dict) and "Earnings Date" in cal and cal["Earnings Date"]:
            ed = cal["Earnings Date"][0]
        elif isinstance(cal, pd.DataFrame) and not cal.empty:
            ed = cal.iloc[0, 0]
        if isinstance(ed, datetime):
            ed = ed.date()
        if isinstance(ed, date):
            days = (ed - datetime.now(ET).date()).days
            return days if 0 <= days <= 14 else None
    except Exception:
        return None
    return None


def scan_option(ticker: str, iv_hist: dict) -> dict:
    try:
        tk = yf.Ticker(ticker)
        hist = tk.history(period="3mo", auto_adjust=True)
        if hist.empty:
            return {"ticker": ticker, "alert": False, "line": f"• **{ticker}**：無價格數據", "atm_iv": None}

        spot = float(hist["Close"].iloc[-1])
        high_today = float(hist["High"].iloc[-1])
        low_today = float(hist["Low"].iloc[-1])
        clv = (spot - low_today) / (high_today - low_today) if high_today > low_today else 0.5
        hv30 = calc_hv30(hist["Close"])

        expiry, dte = pick_monthly_expiry(tk.options)
        if not expiry or dte <= 0:
            return {"ticker": ticker, "alert": False, "line": f"• **{ticker}**：無期權鏈", "atm_iv": None}

        chain = tk.option_chain(expiry)
        calls, puts = chain.calls.copy(), chain.puts.copy()
        for df in (calls, puts):
            for col in ("volume", "openInterest", "bid", "ask", "strike"):
                df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0.0)
            df["mid"] = (df["bid"] + df["ask"]) / 2.0
            df["spread_pct"] = np.where(df["mid"] > 0, (df["ask"] - df["bid"]) / df["mid"], 9.9)

        T = dte / 365.0

        # 自算乾淨 ATM Midpoint IV
        def get_clean_iv(df: pd.DataFrame, target_k: float, opt_type: str) -> float | None:
            valid = df[(df["bid"] > 0) & (df["spread_pct"] <= 0.20)]
            if valid.empty:
                return None
            row = valid.iloc[(valid["strike"] - target_k).abs().argsort()[:1]].iloc[0]
            return calc_bsm_iv(float(row["mid"]), spot, float(row["strike"]), T, opt_type=opt_type)

        atm_c_iv = get_clean_iv(calls, spot, "call")
        atm_p_iv = get_clean_iv(puts, spot, "put")
        atm_ivs = [x for x in (atm_c_iv, atm_p_iv) if x is not None]
        atm_iv = float(np.mean(atm_ivs)) if atm_ivs else None

        # 25-Delta Skew 代理 (OTM Put -6% vs OTM Call +6%)
        put_otm_iv = get_clean_iv(puts, spot * 0.94, "put")
        call_otm_iv = get_clean_iv(calls, spot * 1.06, "call")
        skew = (put_otm_iv - call_otm_iv) * 100 if (put_otm_iv and call_otm_iv) else None

        # 全鏈 P/C
        c_vol_all = int(calls["volume"].sum())
        p_vol_all = int(puts["volume"].sum())
        pc_ratio = p_vol_all / c_vol_all if c_vol_all > 0 else 0.0

        # 單一 Strike 機構掃貨篩選（剔除深實值套利、彩票單與零買價寬盤口失真報價）
        calls["notional"] = calls["volume"] * calls["mid"] * 100.0
        calls["vol_oi"] = np.where(calls["openInterest"] > 0, calls["volume"] / calls["openInterest"], 0.0)
        hot_calls = calls[
            (calls["strike"] >= spot * 0.92)
            & (calls["bid"] > 0)
            & (calls["spread_pct"] <= 0.20)
            & (calls["mid"] >= MIN_MID_PRICE)
            & (calls["volume"] >= MIN_STRIKE_VOL)
            & (calls["vol_oi"] >= MIN_STRIKE_VOL_OI)
            & (calls["notional"] >= MIN_NOTIONAL_USD)
        ].sort_values("notional", ascending=False)

        # 業績日標籤（ETF 無業績日，跳過查詢以減少 API 請求與 404 雜訊）
        earn_days = None if ticker in ETF_LIST else get_earnings_days(tk)
        earn_tag = f" 📅[業績{earn_days}日]" if earn_days is not None else ""

        # IV 水位判斷（優先用自建歷史 IVP，不足 20 日改用 HV30）
        hist_vals = [v for v in iv_hist.get(ticker, {}).values() if isinstance(v, (int, float))]
        iv_tag = ""
        iv_str = "N/A (失真/無盤口)"
        if atm_iv is not None:
            iv_str = f"{atm_iv * 100:.1f}%"
            if len(hist_vals) >= 20:
                ivp = float(np.mean([x < atm_iv for x in hist_vals[-252:]]) * 100)
                iv_str += f" (IVP {ivp:.0f}%, n={min(len(hist_vals), 252)})"
                if ivp >= 75 and earn_days is None:
                    iv_tag = "IV偏高"
            elif not np.isnan(hv30) and atm_iv > hv30 * 1.25 and earn_days is None:
                iv_tag = "IV>HV30"

        # 組合異動行
        if not hot_calls.empty:
            top = hot_calls.iloc[0]
            dir_hint = "偏主買突破" if clv >= 0.65 else ("疑壓頂沽Call" if clv <= 0.35 else "方向中性")
            skew_str = f" | Skew `{skew:+.1f}%`" if skew is not None else ""
            notional_m = top["notional"] / 1e6
            line = (
                f"• **{ticker}** ({expiry}){earn_tag}: 🔥 **大單掃Call** "
                f"`${top['strike']:.1f}C` 額 `${notional_m:.2f}M` (Vol/OI `{top['vol_oi']:.1f}`) | "
                f"IV `{iv_str}` | P/C `{pc_ratio:.2f}`{skew_str} → *{dir_hint}*"
            )
            return {"ticker": ticker, "alert": True, "alert_key": f"{ticker}:{expiry}:{top['strike']}", "line": line, "atm_iv": atm_iv}

        tags = [t for t in [iv_tag] if t]
        tag_txt = f" ⚠️ **[{ '/'.join(tags) }]**" if tags else " → 正常"
        return {
            "ticker": ticker,
            "alert": False,
            "line": f"• **{ticker}** ({expiry}){earn_tag}: IV `{iv_str}` | P/C `{pc_ratio:.2f}`{tag_txt}",
            "atm_iv": atm_iv,
        }

    except Exception as e:
        return {"ticker": ticker, "alert": False, "line": f"• **{ticker}**：掃描失敗 (`{type(e).__name__}`)", "atm_iv": None}


# ================= 6. 去重升級邏輯與發送 =================
def should_push_intraday(macro: dict, opt_results: list[dict], state: dict) -> tuple[bool, list[str]]:
    today_et = datetime.now(ET).strftime("%Y-%m-%d")
    daily = state.get("intraday", {})
    if daily.get("date") != today_et:
        daily = {"date": today_et, "max_vix_lv": 0, "max_score_lv": 0, "stage2_sent": False, "opt_keys": []}

    reasons = []
    if macro["stage2_trigger"] and not daily["stage2_sent"]:
        reasons.append("Stage 2 恐慌拐點觸發")
        daily["stage2_sent"] = True
    if macro["vix_level"] > daily["max_vix_lv"]:
        reasons.append(f"VIX 預警升級 ({macro['vix_sig']})")
        daily["max_vix_lv"] = macro["vix_level"]
    if macro["score_level"] >= 2 and macro["score_level"] > daily["max_score_lv"]:
        reasons.append(f"評分跌入觀察／狙擊區 ({macro['score']})")
        daily["max_score_lv"] = macro["score_level"]

    new_opts = [r["alert_key"] for r in opt_results if r["alert"] and r["alert_key"] not in daily["opt_keys"]]
    if new_opts:
        reasons.append(f"新機構大單掃Call ({len(new_opts)} 隻)")
        daily["opt_keys"].extend(new_opts)

    state["intraday"] = daily
    return len(reasons) > 0, reasons


def send_discord(mode: str, macro: dict, opt_results: list[dict], reasons: list[str]):
    now_hkt = datetime.now(HKT).strftime("%Y-%m-%d %H:%M HKT")
    now_et = datetime.now(ET).strftime("%H:%M ET")

    attack_lines = [r["line"] for r in opt_results if r["ticker"] in ATTACK_LIST]
    defense_lines = [r["line"] for r in opt_results if r["ticker"] in DEFENSE_LIST]
    etf_lines = [r["line"] for r in opt_results if r["ticker"] in ETF_LIST]

    mode_badge = "📌 尾盤固定日報" if mode == "EOD" else f"⚡ 盤中異動觸發（{' / '.join(reasons)}）"

    desc = (
        f"**模式**：{mode_badge}\n"
        f"**綜合評分 (v2)**：`{macro['score']} / 100`（原版對照 `{macro['orig_score']}`）→ {macro['regime']}\n"
        f"**狀態機**：{macro['setup_msg']}\n\n"
        f"**VIX**：`{macro['vix_now']:.2f}`（1日 `{macro['vix_1d']:+.2f}%` | 5日 `{macro['vix_5d']:+.2f}%` | 比率 `{macro['vix_ratio']:.3f}` | 1Y分位 `{macro['vix_252_pct']:.0f}%`）\n"
        f"**VXN**：`{macro['vxn_now']:.2f}` | **10Y債息**：`{macro['tnx_yield']:.3f}%` | **信用 HYG/IEF**：`{macro['credit_pct']:.0f}%` | **市寬 RSP/SPY**：`{macro['breadth_pct']:.0f}%`\n"
        f"**SPY**：`{macro['spy_1d']:+.2f}%` (RSI `{macro['spy_rsi']:.1f}`) | **QQQ**：`{macro['qqq_1d']:+.2f}%` (RSI `{macro['qqq_rsi']:.1f}`)\n"
        f"**VIX 訊號**：{macro['vix_sig']}\n"
        f"**大市背馳**：{macro['mkt_div']}\n"
        f"**科技背馳**：{macro['tech_div']}\n\n"
        f"🎯 **AI／高波動／成長進攻組（單一 Strike ≥ $250k）**\n" + "\n".join(attack_lines) + "\n\n"
        f"🛡️ **大市壓艙石／板塊防守輪動組**\n" + "\n".join(defense_lines) + "\n\n"
        f"📦 **主流大市與商品／板塊 ETF 組**\n" + "\n".join(etf_lines)
    )

    payload = {
        "username": "VIXSCAN v2",
        "embeds": [
            {
                "title": f"📊 美股極端訊號與機構期權掃描 ({now_hkt} | {now_et})",
                "description": desc[:4090],
                "color": macro["color"],
                "footer": {"text": "v2 權重：30% 波動率/期限 + 20% QQQ RSI + 25% HYG/IEF 信用 + 25% RSP/SPY 市寬"},
            }
        ],
    }

    if not WEBHOOK_URL:
        print(desc)
        return

    resp = requests.post(WEBHOOK_URL, json=payload, timeout=15)
    resp.raise_for_status()
    print(f"Discord 推播成功 ({mode})")


def main():
    mode = determine_run_mode()
    if mode == "SKIP":
        print("非美股交易時段，略過執行。")
        sys.exit(0)

    state = load_json(STATE_FILE, {})
    iv_hist = load_json(IV_HIST_FILE, {})

    macro = analyze_macro(state)
    state["armed_dates"] = macro["armed_dates"]

    opt_results = []
    for t in WATCHLIST:
        opt_results.append(scan_option(t, iv_hist))
        time.sleep(1.5)  # 防 Yahoo 429 限流

    if mode == "EOD":
        # 尾盤模式：固定發報 ＋ 寫入乾淨歷史 IV 與回測日誌
        send_discord("EOD", macro, opt_results, [])
        for r in opt_results:
            if r["atm_iv"] is not None:
                iv_hist.setdefault(r["ticker"], {})[macro["asof"]] = round(r["atm_iv"], 4)
        save_json(IV_HIST_FILE, iv_hist)
        append_csv_log({
            "date": macro["asof"],
            "score_v2": macro["score"],
            "score_orig": macro["orig_score"],
            "vix": round(macro["vix_now"], 2),
            "vix_ratio": round(macro["vix_ratio"], 3),
            "qqq_rsi": round(macro["qqq_rsi"], 1),
            "credit_pct": round(macro["credit_pct"], 1),
            "breadth_pct": round(macro["breadth_pct"], 1),
            "vix_level": macro["vix_level"],
            "stage2_trigger": int(macro["stage2_trigger"]),
            "opt_alerts": ";".join([r["ticker"] for r in opt_results if r["alert"]]),
        })
    else:
        # 盤中模式：有新異動或升級先發報
        push, reasons = should_push_intraday(macro, opt_results, state)
        if push:
            send_discord("INTRADAY", macro, opt_results, reasons)
        else:
            print("盤中無新異動或已推播過同級訊號，保持靜默。")

    save_json(STATE_FILE, state)


if __name__ == "__main__":
    main()
