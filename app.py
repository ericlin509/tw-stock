import streamlit as st
import requests
import pandas as pd
from datetime import datetime

st.set_page_config(
    page_title="台股自選股即時查詢",
    page_icon="📈",
    layout="centered"
)

# 預設名單
DEFAULT_STOCKS = ["2330", "2317", "2454", "2303", "2881"]

# 初始化 session state
if "stocks" not in st.session_state:
    st.session_state.stocks = DEFAULT_STOCKS.copy()

st.title("📈 台股自選股")
st.caption("自行新增名單 → 一鍵查詢即時股價與漲幅")

# ===== 新增股票 =====
st.subheader("新增股票")
col1, col2 = st.columns([3, 1])

with col1:
    new_code = st.text_input(
        "輸入股票代號",
        placeholder="例如 2330 或 6488",
        max_chars=6,
        label_visibility="collapsed"
    )

with col2:
    add_btn = st.button("新增", use_container_width=True)

if add_btn and new_code:
    code = new_code.strip().upper().replace(".TW", "").replace(".TWO", "")
    if not code.isdigit() or not (4 <= len(code) <= 6):
        st.error("請輸入正確的台股代號（4～6 位數字）")
    elif code in st.session_state.stocks:
        st.warning(f"{code} 已經在名單中了")
    else:
        st.session_state.stocks.append(code)
        st.success(f"已新增 {code}")
        st.rerun()

# ===== 目前名單 =====
st.subheader("目前名單")

if not st.session_state.stocks:
    st.info("還沒有股票，請先新增")
else:
    # 顯示可刪除的標籤
    cols = st.columns(min(5, len(st.session_state.stocks)))
    for i, code in enumerate(st.session_state.stocks):
        with cols[i % 5]:
            if st.button(f"❌ {code}", key=f"del_{code}"):
                st.session_state.stocks.remove(code)
                st.rerun()

# ===== 執行查詢 =====
st.divider()
run_btn = st.button("🔍 執行查詢", type="primary", use_container_width=True)

def fetch_quotes(codes: list[str]) -> pd.DataFrame:
    """從證交所 MIS 抓取即時行情"""
    if not codes:
        return pd.DataFrame()

    tse_list = "|".join([f"tse_{c}.tw" for c in codes])
    otc_list = "|".join([f"otc_{c}.tw" for c in codes])
    ex_ch = f"{tse_list}|{otc_list}"

    url = f"https://mis.twse.com.tw/stock/api/getStockInfo.jsp?ex_ch={ex_ch}&json=1&delay=0"

    try:
        res = requests.get(url, timeout=10)
        res.raise_for_status()
        data = res.json()
        arr = data.get("msgArray", [])

        # 用代號當 key
        quote_map = {}
        for item in arr:
            code = item.get("c")
            if not code or code not in codes:
                continue
            # 優先保留有價格的資料
            if code not in quote_map or (item.get("z") and item.get("z") != "-"):
                quote_map[code] = item

        rows = []
        for code in codes:
            item = quote_map.get(code)
            if not item:
                rows.append({
                    "代號": code,
                    "名稱": "查無資料",
                    "現價": None,
                    "漲跌": None,
                    "漲跌幅(%)": None
                })
                continue

            try:
                price = float(item.get("z", 0))
                prev = float(item.get("y", 0))
                name = item.get("n") or item.get("nf") or "—"

                change = price - prev if prev else None
                change_pct = (change / prev * 100) if prev else None

                rows.append({
                    "代號": code,
                    "名稱": name,
                    "現價": round(price, 2) if price else None,
                    "漲跌": round(change, 2) if change is not None else None,
                    "漲跌幅(%)": round(change_pct, 2) if change_pct is not None else None
                })
            except Exception:
                rows.append({
                    "代號": code,
                    "名稱": item.get("n", "—"),
                    "現價": None,
                    "漲跌": None,
                    "漲跌幅(%)": None
                })

        return pd.DataFrame(rows)

    except Exception as e:
        st.error(f"查詢失敗：{e}")
        return pd.DataFrame()


if run_btn:
    if not st.session_state.stocks:
        st.warning("請先新增至少一檔股票")
    else:
        with st.spinner("查詢中…"):
            df = fetch_quotes(st.session_state.stocks)

        if not df.empty:
            st.subheader("查詢結果")
            st.caption(f"更新時間：{datetime.now().strftime('%H:%M:%S')}")

            # 顏色標示
            def color_change(val):
                if pd.isna(val):
                    return ""
                if val > 0:
                    return "color: #22c55e; font-weight: bold"
                elif val < 0:
                    return "color: #ef4444; font-weight: bold"
                return ""

            styled = df.style.map(color_change, subset=["漲跌", "漲跌幅(%)"])
            st.dataframe(styled, use_container_width=True, hide_index=True)

            st.caption(f"共 {len(df)} 檔股票")

st.divider()
st.caption("資料來源：臺灣證券交易所 MIS 即時行情｜僅供參考，不構成投資建議")