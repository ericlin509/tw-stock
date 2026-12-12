import time

import pandas as pd
import requests
import streamlit as st

# ============================================================
# 剛起漲優化參數（之後要微調，先改這裡）
# ============================================================
# 平衡版：核心條件不能少，但品質用評分分級，不用一道道硬門檻把股票全擋掉。
# 綜合模式 75分以上=A級強訊號、65-74=B級、55-64=C級觀察。
VOL_RATIO_MIN = 1.3          # 量比門檻：最新每小時量 / 前10根每小時量中位數
VOL_RATIO_2BAR_MIN = 1.5     # 2根提早訊號雜訊多，量比要求稍高
HONG_VOL_RATIO_MIN = 1.4     # 三連紅吞是確認型條件，量比要求介於兩者之間
BREAKOUT_MIN_PCT = 0.1       # 至少突破整理區高點 0.1%
BREAKOUT_MAX_PCT = 7.0       # 突破超過 7% 視為已漲一段，不算剛起漲
BASE_RANGE_MAX_PCT = 20.0    # 突破前10根（約5個交易日）整理區寬度上限
BASE_TREND_MAX_PCT = 15.0    # 整理區首尾收盤變化上限，避免前段已急漲/急跌
GAIN_5D_MAX_PCT = 20.0       # 近5個交易日漲幅上限
MA_DISTANCE_MAX_PCT = 15.0   # 距前20根3H均價上限，避免離均線太遠追高
CLOSE_POSITION_MIN = 0.55    # 收盤位置下限，過濾明顯長上影
STRONG_CLOSE_POSITION = 0.65  # 強陽線的收盤位置要求
STRONG_BODY_MIN_PCT = 0.5    # 強陽線實體至少 0.5%
MIN_EST_TURNOVER = 5_000_000  # 綜合模式估計整根3H成交金額下限（元）
SCORE_MIN = 55               # 綜合模式評分門檻（C級觀察起跳）

SLEEP_SEC = 0.6
HEADERS = {"User-Agent": "Mozilla/5.0"}

MODES = [
    # === 第一優先：剛起漲 ===
    "剛起漲綜合（整理突破+量增）",
    "3H 三連紅吞 + 突破區間整理",
    "最新3根陽線 + 成交量放大 + 突破高點",
    # === 第二優先：提早觀察 / 單項確認 ===
    "最新2根陽線 + 成交量放大",
    "最新3根陽線 + 成交量放大",
    "最新3根陽線 + 突破高點",
    # === 其他補充 ===
    "最新2根連續陽線",
    "最新3根連續陽線",
    "最新5根連續陽線",
    "最近8根中連續3根陽線",
    "最近6根中有4根以上陽線",
    "以上任一條件",
]


@st.cache_data(ttl=3600)
def get_all_stocks():
    stocks = []
    try:
        r = requests.get(
            "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL",
            headers=HEADERS,
            timeout=15,
        )
        df = pd.DataFrame(r.json())
        df = df[df["Code"].str.match(r"^\d{4}$")].copy()
        for _, row in df.iterrows():
            stocks.append(
                {
                    "Code": row["Code"],
                    "Name": row["Name"],
                    "Symbol": row["Code"] + ".TW",
                    "Market": "上市",
                    "Volume": pd.to_numeric(row.get("TradeVolume", 0), errors="coerce"),
                }
            )
    except Exception:
        pass

    try:
        r = requests.get(
            "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes",
            headers=HEADERS,
            timeout=15,
        )
        for item in r.json():
            code = str(item.get("SecuritiesCompanyCode", "")).strip()
            name = str(item.get("CompanyName", "")).strip()
            if code.isdigit() and len(code) == 4:
                stocks.append(
                    {
                        "Code": code,
                        "Name": name,
                        "Symbol": code + ".TWO",
                        "Market": "上櫃",
                        "Volume": pd.to_numeric(
                            item.get("TradingShares", 0), errors="coerce"
                        ),
                    }
                )
    except Exception:
        pass

    if not stocks:
        return pd.DataFrame()
    return (
        pd.DataFrame(stocks)
        .drop_duplicates(subset=["Code"])
        .sort_values("Volume", ascending=False)
    )


def fetch_1h(symbol):
    """抓 Yahoo 1H 資料。改抓 1 個月，才有足夠資料看整理區與位置。"""
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
    params = {"interval": "1h", "range": "1mo"}
    try:
        r = requests.get(url, params=params, headers=HEADERS, timeout=10)
        data = r.json()
        result = data["chart"]["result"][0]
        ts = result["timestamp"]
        q = result["indicators"]["quote"][0]
        return pd.DataFrame(
            {
                "time": pd.to_datetime(ts, unit="s")
                .tz_localize("UTC")
                .tz_convert("Asia/Taipei"),
                "open": q["open"],
                "high": q["high"],
                "low": q["low"],
                "close": q["close"],
                "volume": q["volume"],
            }
        ).dropna()
    except Exception:
        return None


def to_3h(df):
    """
    合成 3H K 線，並校正上午/下午時長不同造成的量能偏差。

    台股 3H 實際切成 09:00-12:00（3小時）與 12:00-13:30（1.5小時）。
    量能一律換成「每小時成交量」再比較；盤中未完成的 K 線，
    用已交易時間估算每小時量，並標記 is_complete=False。
    """
    if df is None or len(df) < 3:
        return None

    df = df.set_index("time")
    out = (
        df.resample("3h")
        .agg(
            {
                "open": "first",
                "high": "max",
                "low": "min",
                "close": "last",
                "volume": "sum",
            }
        )
        .dropna()
        .reset_index()
    )
    if out.empty:
        return None

    now = pd.Timestamp.now(tz="Asia/Taipei")
    nominal_hours = []
    effective_hours = []
    is_complete = []

    for start in out["time"]:
        if start.hour == 9:
            nominal = 3.0
            end = start + pd.Timedelta(hours=3)
        elif start.hour == 12:
            nominal = 1.5
            end = start + pd.Timedelta(hours=1.5)
        else:
            nominal = 3.0
            end = start + pd.Timedelta(hours=3)

        nominal_hours.append(nominal)
        if now >= end:
            effective_hours.append(nominal)
            is_complete.append(True)
        elif now <= start:
            effective_hours.append(nominal)
            is_complete.append(False)
        else:
            elapsed = (now - start).total_seconds() / 3600
            # 開盤後太早時量能外推很不穩，至少用 0.5 小時當分母
            effective_hours.append(max(elapsed, 0.5))
            is_complete.append(False)

    out["nominal_hours"] = nominal_hours
    out["effective_hours"] = effective_hours
    out["is_complete"] = is_complete
    out["vol_per_hour"] = out["volume"] / out["effective_hours"]
    return out


def is_yang(row):
    """嚴格陽線：平盤不算。"""
    return row["close"] > row["open"]


def close_position(row):
    """收盤在K線高低區間的位置，1=收最高，0=收最低。"""
    span = row["high"] - row["low"]
    if span <= 0:
        return 1.0 if row["close"] >= row["open"] else 0.0
    return (row["close"] - row["low"]) / span


def body_pct(row):
    if row["open"] <= 0:
        return 0.0
    return (row["close"] - row["open"]) / row["open"] * 100


def is_strong_yang(row):
    return (
        is_yang(row)
        and body_pct(row) >= STRONG_BODY_MIN_PCT
        and close_position(row) >= STRONG_CLOSE_POSITION
    )


def consecutive_yang(df3h, n):
    """最新 n 根皆陽線，且收盤逐根墊高。"""
    if len(df3h) < n:
        return False
    r = df3h.tail(n)
    if not all(is_yang(r.iloc[i]) for i in range(n)):
        return False
    return all(r.iloc[i + 1]["close"] > r.iloc[i]["close"] for i in range(n - 1))


def base_stats(df3h, pattern_len, base_len=10):
    """
    突破型態之前的整理區統計。
    pattern_len=3 時，看最後3根之前的10根（約5個交易日）。
    """
    if len(df3h) < pattern_len + base_len:
        return None
    base = df3h.iloc[-(pattern_len + base_len) : -pattern_len]
    last_close = df3h.iloc[-1]["close"]
    base_high = base["high"].max()
    base_low = base["low"].min()
    if base_high <= 0 or base_low <= 0:
        return None
    return {
        "base_high": base_high,
        "base_low": base_low,
        "breakout_pct": (last_close / base_high - 1) * 100,
        "base_range_pct": (base_high / base_low - 1) * 100,
        "base_trend_pct": (base.iloc[-1]["close"] / base.iloc[0]["close"] - 1) * 100,
    }


def compute_metrics(df3h):
    last = df3h.iloc[-1]

    # 量比：