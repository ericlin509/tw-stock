from concurrent.futures import ThreadPoolExecutor, as_completed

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

MAX_WORKERS = 8  # 平行抓取同時檔數（溫和平行，避免被 Yahoo 限流）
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


@st.cache_data(ttl=120, show_spinner=False)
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

    # 量比：最新每小時量 / 前10根每小時量中位數（中位數較不受單根爆量影響）
    vol_ratio = None
    if len(df3h) >= 11:
        prev_vol = df3h.iloc[-11:-1]["vol_per_hour"]
        median_vol = prev_vol.median()
        if pd.notna(median_vol) and median_vol > 0:
            vol_ratio = last["vol_per_hour"] / median_vol

    # 位置：近5日/10日漲幅、距前20根3H均價（約10個交易日均價）
    gain_5d_pct = None
    if len(df3h) >= 11 and df3h.iloc[-11]["close"] > 0:
        gain_5d_pct = (last["close"] / df3h.iloc[-11]["close"] - 1) * 100

    gain_10d_pct = None
    if len(df3h) >= 21 and df3h.iloc[-21]["close"] > 0:
        gain_10d_pct = (last["close"] / df3h.iloc[-21]["close"] - 1) * 100

    ma_distance_pct = None
    if len(df3h) >= 21:
        ma20 = df3h.iloc[-21:-1]["close"].mean()
        if ma20 > 0:
            ma_distance_pct = (last["close"] / ma20 - 1) * 100

    # 估計整根3H成交金額（盤中未完成K用每小時量外推）
    est_turnover = last["close"] * last["vol_per_hour"] * last["nominal_hours"]

    # 過關收盤：盤中掃到時，收盤至少要守住多少才算正式訊號
    # 取三者最高：收盤位置0.55、前一根高點、整理區高點+0.1%
    base3_tmp = base_stats(df3h, pattern_len=3)
    prev_high = df3h.iloc[-2]["high"] if len(df3h) >= 2 else last["high"]
    required_close = max(
        last["low"] + CLOSE_POSITION_MIN * (last["high"] - last["low"]),
        (base3_tmp["base_high"] * (1 + BREAKOUT_MIN_PCT / 100)) if base3_tmp else 0,
    )
    # 3號紅吞另外要求收盤站上前一根高點，守價更高
    required_close_hong = max(required_close, prev_high)

    return {
        "vol_ratio": vol_ratio,
        "gain_5d_pct": gain_5d_pct,
        "gain_10d_pct": gain_10d_pct,
        "ma_distance_pct": ma_distance_pct,
        "close_position": close_position(last),
        "prev_high": prev_high,
        "required_close": required_close,
        "required_close_hong": required_close_hong,
        "body_pct": body_pct(last),
        "est_turnover": est_turnover,
        "is_complete": bool(last["is_complete"]),
        "base3": base_stats(df3h, pattern_len=3),
        "base2": base_stats(df3h, pattern_len=2),
    }


def score_early_breakout(df3h, metrics, base):
    """剛起漲評分 0-100：整理越窄、突破越剛好、量越大、位置越低，分數越高。"""
    if base is None or metrics["vol_ratio"] is None:
        return 0

    score = 0.0

    # 整理區（20分）
    if base["base_range_pct"] <= 10:
        score += 20
    elif base["base_range_pct"] <= 15:
        score += 15
    elif base["base_range_pct"] <= BASE_RANGE_MAX_PCT:
        score += 10

    # 突破幅度（20分）：剛突破最好，衝太遠扣分
    bp = base["breakout_pct"]
    if 0.1 <= bp <= 3.5:
        score += 20
    elif 3.5 < bp <= BREAKOUT_MAX_PCT:
        score += 12
    elif 0 < bp < 0.1:
        score += 8

    # 量比（25分）
    vr = metrics["vol_ratio"]
    if vr >= 2.5:
        score += 25
    elif vr >= 2.0:
        score += 21
    elif vr >= 1.5:
        score += 16
    elif vr >= VOL_RATIO_MIN:
        score += 12
    elif vr >= 1.1:
        score += 6

    # K線強度（20分）
    if consecutive_yang(df3h, 3):
        score += 12
    elif consecutive_yang(df3h, 2):
        score += 8
    if is_strong_yang(df3h.iloc[-1]):
        score += 8
    elif metrics["close_position"] >= STRONG_CLOSE_POSITION:
        score += 4

    # 位置（15分）：近5日漲越少越像剛起漲
    gain5 = metrics["gain_5d_pct"]
    if gain5 is not None:
        if gain5 <= 10:
            score += 15
        elif gain5 <= 15:
            score += 10
        elif gain5 <= GAIN_5D_MAX_PCT:
            score += 5

    return round(score)


def score_tier(score, vol_ratio=None):
    # A級除了分數夠，量比也要真的放大，避免量普通卻掛強訊號
    if score >= 75 and vol_ratio is not None and vol_ratio >= 1.5:
        return "A級強訊號"
    if score >= 65:
        return "B級"
    if score >= SCORE_MIN:
        return "C級觀察"
    return ""


def check_conditions(df3h, mode):
    """
    回傳 (是否命中, 命中原因, 指標 dict)。
    指標供結果表顯示量比、突破幅度、評分等。
    """
    empty_metrics = {
        "vol_ratio": None,
        "gain_5d_pct": None,
        "gain_10d_pct": None,
        "ma_distance_pct": None,
        "close_position": None,
        "body_pct": None,
        "est_turnover": None,
        "is_complete": None,
        "base3": None,
        "base2": None,
        "score": 0,
        "tier": "",
        "breakout_pct": None,
        "base_range_pct": None,
    }
    if df3h is None or len(df3h) < 8:
        return False, "", empty_metrics

    metrics = compute_metrics(df3h)
    last = df3h.iloc[-1]

    pattern2 = consecutive_yang(df3h, 2)
    pattern3 = consecutive_yang(df3h, 3)
    pattern5 = consecutive_yang(df3h, 5)

    # 最近8根中連續3根陽線（型態可以不是最新，但最新一根須為陽線，避免強勢已結束）
    pattern_8in3 = False
    if len(df3h) >= 8 and is_yang(last):
        r = df3h.tail(8).reset_index(drop=True)
        for i in range(len(r) - 2):
            if all(is_yang(r.iloc[i + j]) for j in range(3)):
                pattern_8in3 = True
                break

    # 最近6根中4根以上陽線，且最新一根陽線、收盤高於6根前，避免舊強勢
    yang_count_6 = None
    pattern_6in4 = False
    if len(df3h) >= 6:
        r = df3h.tail(6)
        yang_count_6 = sum(is_yang(r.iloc[i]) for i in range(6))
        pattern_6in4 = (
            yang_count_6 >= 4
            and is_yang(last)
            and last["close"] > r.iloc[0]["close"]
        )

    vol_ratio = metrics["vol_ratio"]
    vol_up = vol_ratio is not None and vol_ratio >= VOL_RATIO_MIN
    vol_up_2bar = vol_ratio is not None and vol_ratio >= VOL_RATIO_2BAR_MIN
    close_strong = metrics["close_position"] >= CLOSE_POSITION_MIN

    # 突破：以型態開始前的整理區高點為準，不再只看前5根
    base3 = metrics["base3"]
    base2 = metrics["base2"]
    breakout3 = (
        base3 is not None and base3["breakout_pct"] >= BREAKOUT_MIN_PCT
    )
    breakout2 = (
        base2 is not None and base2["breakout_pct"] >= BREAKOUT_MIN_PCT
    )

    # 位置過濾：已漲太多或離均線太遠，不算剛起漲
    not_extended = True
    if metrics["gain_5d_pct"] is not None and metrics["gain_5d_pct"] > GAIN_5D_MAX_PCT:
        not_extended = False
    if (
        metrics["ma_distance_pct"] is not None
        and metrics["ma_distance_pct"] > MA_DISTANCE_MAX_PCT
    ):
        not_extended = False

    def consolidation_ok(base):
        return (
            base is not None
            and base["base_range_pct"] <= BASE_RANGE_MAX_PCT
            and abs(base["base_trend_pct"]) <= BASE_TREND_MAX_PCT
            and BREAKOUT_MIN_PCT <= base["breakout_pct"] <= BREAKOUT_MAX_PCT
        )

    # --- 剛起漲綜合：3根確認，或2根強陽提早訊號 ---
    early_base = base3 if pattern3 else base2
    score = score_early_breakout(df3h, metrics, early_base)
    metrics["score"] = score
    metrics["tier"] = score_tier(score, metrics["vol_ratio"])
    if early_base is not None:
        metrics["breakout_pct"] = early_base["breakout_pct"]
        metrics["base_range_pct"] = early_base["base_range_pct"]
    else:
        metrics["breakout_pct"] = None
        metrics["base_range_pct"] = None

    pattern_early = pattern3 or (pattern2 and is_strong_yang(last))
    early_hit = (
        pattern_early
        and consolidation_ok(early_base)
        and vol_up
        and close_strong
        and not_extended
        and metrics["est_turnover"] >= MIN_EST_TURNOVER
        and score >= SCORE_MIN
    )

    # --- 三連紅吞優化版 ---
    # 三根陽線收盤墊高、最新實體不縮小、收盤站上前一根高點，
    # 加上整理區突破、量比、位置過濾。
    hong_hit = False
    hong_vol_up = vol_ratio is not None and vol_ratio >= HONG_VOL_RATIO_MIN
    if pattern3 and consolidation_ok(base3) and hong_vol_up and close_strong:
        last3 = df3h.tail(3)
        bodies = [abs(body_pct(last3.iloc[i])) for i in range(3)]
        body_not_shrinking = bodies[2] >= 0.8 * (bodies[0] + bodies[1]) / 2
        close_above_prev_high = last["close"] > last3.iloc[1]["high"]
        gain_ok = (
            metrics["gain_5d_pct"] is None or metrics["gain_5d_pct"] <= 22
        )
        hong_hit = body_not_shrinking and close_above_prev_high and gain_ok

    # 依模式回傳
    if mode == "剛起漲綜合（整理突破+量增）":
        label = f"剛起漲綜合（{metrics['tier']}）" if early_hit else ""
        return early_hit, label, metrics
    if mode == "3H 三連紅吞 + 突破區間整理":
        return hong_hit, "3H三連紅吞+突破整理" if hong_hit else "", metrics
    if mode == "最新3根陽線 + 成交量放大 + 突破高點":
        hit = pattern3 and vol_up and breakout3 and close_strong
        return hit, "最新3根 + 量增 + 突破" if hit else "", metrics
    if mode == "最新3根陽線 + 成交量放大":
        hit = pattern3 and vol_up and close_strong
        return hit, "最新3根 + 量增" if hit else "", metrics
    if mode == "最新3根陽線 + 突破高點":
        hit = pattern3 and breakout3 and close_strong
        return hit, "最新3根 + 突破" if hit else "", metrics
    if mode == "最新2根陽線 + 成交量放大":
        hit = pattern2 and vol_up_2bar and is_strong_yang(last)
        return hit, "最新2根 + 量增" if hit else "", metrics
    if mode == "最新2根連續陽線":
        return pattern2, "最新2根連續陽線" if pattern2 else "", metrics
    if mode == "最新3根連續陽線":
        return pattern3, "最新3根連續陽線" if pattern3 else "", metrics
    if mode == "最新5根連續陽線":
        return pattern5, "最新5根連續陽線" if pattern5 else "", metrics
    if mode == "最近8根中連續3根陽線":
        return pattern_8in3, "最近8根中連續3根陽線" if pattern_8in3 else "", metrics
    if mode == "最近6根中有4根以上陽線":
        label = f"6根中{yang_count_6}根陽線" if pattern_6in4 else ""
        return pattern_6in4, label, metrics

    # 以上任一條件：只認型態/綜合訊號，只有量增或只有突破不算
    reasons = []
    if early_hit:
        reasons.append(f"剛起漲綜合（{metrics['tier']}）")
    if hong_hit:
        reasons.append("3H三連紅吞+突破整理")
    if pattern3 and vol_up and breakout3 and close_strong:
        reasons.append("最新3根 + 量增 + 突破")
    elif pattern3 and vol_up and close_strong:
        reasons.append("最新3根 + 量增")
    elif pattern3 and breakout3 and close_strong:
        reasons.append("最新3根 + 突破")
    if pattern2 and vol_up_2bar and is_strong_yang(last):
        reasons.append("最新2根 + 量增")
    if pattern5:
        reasons.append("最新5根連續陽線")
    elif pattern3:
        reasons.append("最新3根連續陽線")
    elif pattern2:
        reasons.append("最新2根連續陽線")
    if pattern_8in3:
        reasons.append("最近8根中連續3根陽線")
    if pattern_6in4:
        reasons.append(f"6根中{yang_count_6}根陽線")

    return bool(reasons), " + ".join(reasons), metrics


def fmt(value, digits=2):
    if value is None or pd.isna(value):
        return ""
    return round(float(value), digits)


def main():
    st.set_page_config(page_title="台股 3H 強勢篩選", layout="wide")
    st.title("台股 3H K線 強勢篩選（上市+上櫃）")
    st.caption(
        "剛起漲平衡版：核心條件保留、品質用評分分級"
        "（A級75分以上、B級65-74、C級55-64觀察），避免門檻太嚴找不到股票。"
    )

    mode = st.selectbox("篩選條件", MODES)
    max_stocks = st.slider("掃描數量", 50, 500, 300)
    force_codes = st.text_input("強制加入的股票代號（逗號分隔）", "3564,6590")

    if st.button("開始掃描", type="primary"):
        with st.spinner("準備中..."):
            all_stocks = get_all_stocks()
            if all_stocks.empty:
                st.error("無法取得股票清單")
                st.stop()

            force_list = [c.strip() for c in force_codes.split(",") if c.strip()]
            force_df = all_stocks[all_stocks["Code"].isin(force_list)]
            top_df = all_stocks.head(max_stocks)
            stocks = pd.concat([force_df, top_df]).drop_duplicates(subset=["Code"])

            results = []
            fail_count = 0
            progress = st.progress(0)
            status = st.empty()
            rows = list(stocks.itertuples())
            total = len(rows)
            done = 0

            # 平行抓取：同時抓 MAX_WORKERS 檔，不再一檔一檔等
            fetched = {}
            with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
                futures = {pool.submit(fetch_1h, row.Symbol): row for row in rows}
                for fut in as_completed(futures):
                    row = futures[fut]
                    try:
                        fetched[row.Code] = fut.result()
                    except Exception:
                        fetched[row.Code] = None
                    done += 1
                    status.text(f"抓取中 {done}/{total}")
                    progress.progress(done / total)

            for row in rows:
                df1h = fetched.get(row.Code)
                if df1h is None:
                    fail_count += 1
                    continue
                df3h = to_3h(df1h)
                hit, reason, metrics = check_conditions(df3h, mode)
                if hit:
                    last = df3h.iloc[-1]
                    vol = int(last["volume"]) if pd.notna(last["volume"]) else 0
                    prev_close = (
                        df3h.iloc[-2]["close"] if len(df3h) >= 2 else last["close"]
                    )
                    change_pct = (
                        round((last["close"] - prev_close) / prev_close * 100, 2)
                        if prev_close > 0
                        else 0
                    )
                    results.append(
                        {
                            "代號": row.Code,
                            "名稱": row.Name,
                            "市場": row.Market,
                            "評分": metrics["score"],
                            "等級": metrics["tier"],
                            "最新收盤": round(last["close"], 2),
                            "3H漲幅%": change_pct,
                            "近5日漲幅%": fmt(metrics["gain_5d_pct"]),
                            "量比": fmt(metrics["vol_ratio"]),
                            "突破%": fmt(metrics["breakout_pct"]),
                            "整理區寬度%": fmt(metrics["base_range_pct"]),
                            "收盤位置": fmt(metrics["close_position"]),
                            "過關收盤": round(metrics["required_close"], 2),
                            "紅吞守價": round(metrics["required_close_hong"], 2),
                            "前根高點": round(metrics["prev_high"], 2),
                            "成交量": f"{vol:,}",
                            "K線狀態": "已完成" if metrics["is_complete"] else "盤中未完成",
                            "符合條件": reason,
                            "時間": last["time"].strftime("%m-%d %H:%M"),
                        }
                    )

            status.empty()

            if fail_count > 0:
                st.info(f"有 {fail_count} 檔資料抓取失敗")

            if results:
                df_result = pd.DataFrame(results)
                # 依評分排序，不再依漲幅排序，避免已衝最兇的排最前面
                df_result = df_result.sort_values(
                    ["評分", "量比"], ascending=False
                )
                st.success(f"找到 {len(results)} 檔")
                st.dataframe(df_result, use_container_width=True, hide_index=True)
            else:
                st.warning("沒有找到符合條件的股票")


if __name__ == "__main__":
    main()
