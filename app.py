import streamlit as st
import requests
import time
from datetime import datetime

st.set_page_config(
    page_title="台股 + 美股 自選股",
    page_icon="📈",
    layout="centered"
)

# ========== 樣式 ==========
st.markdown("""
<style>
    .stApp { background-color: #0f1419; }
    .block-container { padding-top: 1.5rem; }
    h1 { color: #e7ecf3 !important; }
    .stock-chip {
        display: inline-block;
        background: #1a2332;
        border: 1px solid #2d3a4f;
        border-radius: 999px;
        padding: 4px 12px;
        margin: 4px;
        color: #e7ecf3;
        font-size: 0.95rem;
    }
    .up { color: #22c55e; font-weight: 600; }
    .down { color: #ef4444; font-weight: 600; }
    .flat { color: #94a3b8; }
</style>
""", unsafe_allow_html=True)

# ========== 工具函式 ==========
def detect_market(code: str) -> str:
    """有數字 → 台股，純英文 → 美股"""
    return "TW" if any(c.isdigit() for c in code) else "US"

def normalize_code(code: str) -> str:
    return code.strip().upper().replace(".TW", "").replace(".TWO", "").replace(".US", "")

def is_valid(code: str, market: str) -> bool:
    if market == "TW":
        return 4 <= len(code) <= 6 and code.isalnum()
    return 1 <= len(code) <= 5 and code.isalpha()

def load_from_url() -> list[dict]:
    """從網址參數讀取名單"""
    raw = st.query_params.get("list", "")
    if not raw:
        return [
            {"code": "2330", "market": "TW"},
            {"code": "2317", "market": "TW"},
            {"code": "00685L", "market": "TW"},
            {"code": "AAPL", "market": "US"},
            {"code": "TSLA", "market": "US"},
        ]
    stocks = []
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        if ":" in item:
            code, market = item.split(":", 1)
        else:
            code = item
            market = detect_market(code)
        code = normalize_code(code)
        if is_valid(code, market):
            stocks.append({"code": code, "market": market})
    return stocks

def save_to_url(stocks: list[dict]):
    """把名單寫回網址"""
    if not stocks:
        st.query_params.clear()
        return
    # 格式：2330:TW,AAPL:US
    parts = [f"{s['code']}:{s['market']}" for s in stocks]
    st.query_params["list"] = ",".join(parts)

def fetch_quote(code: str, market: str) -> dict:
    """用 Yahoo Finance 查詢（伺服器端，無 CORS 問題）"""
    symbol = f"{code}.TW" if market == "TW" else code
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?interval=1d&range=2d"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
    }
    try:
        r = requests.get(url, headers=headers, timeout=8)
        r.raise_for_status()
        data = r.json()
        meta = data.get("chart", {}).get("result", [{}])[0].get("meta", {})
        if not meta or meta.get("regularMarketPrice") is None:
            return {"found": False, "name": "查無資料"}

        price = meta["regularMarketPrice"]
        prev = meta.get("chartPreviousClose") or meta.get("previousClose")
        name = meta.get("shortName") or meta.get("longName") or code

        change = None
        change_pct = None
        if prev:
            change = price - prev
            change_pct = (change / prev) * 100

        return {
            "found": True,
            "name": name,
            "price": price,
            "change": change,
            "change_pct": change_pct
        }
    except Exception as e:
        return {"found": False, "name": f"錯誤: {str(e)[:30]}"}

# ========== 主程式 ==========
st.title("📈 台股 + 美股 自選股")
st.caption("支援上市、上櫃、ETF、美股｜名單會寫在網址裡，收藏網址即可永久記住")

# 初始化名單
if "stocks" not in st.session_state:
    st.session_state.stocks = load_from_url()
    save_to_url(st.session_state.stocks)

# ----- 新增股票 -----
st.subheader("新增股票")
col1, col2 = st.columns([3, 1])
with col1:
    new_code = st.text_input(
        "輸入代號",
        placeholder="台股 2330 / 00685L 或 美股 AAPL",
        label_visibility="collapsed"
    )
with col2:
    add_clicked = st.button("新增", use_container_width=True)

if add_clicked and new_code:
    code = normalize_code(new_code)
    market = detect_market(code)
    if not is_valid(code, market):
        st.error("代號格式不正確（台股 4~6 碼，美股 1~5 個英文字母）")
    elif any(s["code"] == code and s["market"] == market for s in st.session_state.stocks):
        st.warning(f"{code} 已經在名單中")
    else:
        st.session_state.stocks.append({"code": code, "market": market})
        save_to_url(st.session_state.stocks)
        st.success(f"已新增 {code}（{market}）")
        st.rerun()

# ----- 目前名單 -----
st.subheader("目前名單")
if not st.session_state.stocks:
    st.info("還沒有股票，請先新增")
else:
    # 顯示 chips + 刪除按鈕
    for i, s in enumerate(st.session_state.stocks):
        c1, c2 = st.columns([5, 1])
        with c1:
            st.markdown(f'<span class="stock-chip">{s["code"]} <small style="opacity:0.6">{s["market"]}</small></span>', unsafe_allow_html=True)
        with c2:
            if st.button("刪除", key=f"del_{i}", use_container_width=True):
                st.session_state.stocks.pop(i)
                save_to_url(st.session_state.stocks)
                st.rerun()

# ----- 查詢按鈕 -----
st.divider()
if st.button("🚀 執行查詢", type="primary", use_container_width=True):
    if not st.session_state.stocks:
        st.warning("請先新增至少一檔股票")
    else:
        with st.spinner("查詢中…"):
            results = []
            for s in st.session_state.stocks:
                quote = fetch_quote(s["code"], s["market"])
                results.append({**s, **quote})
                time.sleep(0.15)  # 避免太快被擋

        st.subheader("查詢結果")
        st.caption(f"更新時間：{datetime.now().strftime('%H:%M:%S')}")

        # 表格
        rows = []
        for r in results:
            if not r.get("found") or r.get("price") is None:
                rows.append({
                    "代號": r["code"],
                    "市場": r["market"],
                    "名稱": r.get("name", "查無資料"),
                    "現價": "—",
                    "漲跌": "—",
                    "漲跌幅": "—"
                })
            else:
                change = r["change"]
                pct = r["change_pct"]
                sign = "+" if change and change > 0 else ""
                rows.append({
                    "代號": r["code"],
                    "市場": r["market"],
                    "名稱": r["name"],
                    "現價": f"{r['price']:.2f}",
                    "漲跌": f"{sign}{change:.2f}" if change is not None else "—",
                    "漲跌幅": f"{sign}{pct:.2f}%" if pct is not None else "—"
                })

        st.dataframe(rows, use_container_width=True, hide_index=True)

        # 簡單文字顏色提示
        for r in results:
            if r.get("found") and r.get("change") is not None:
                color = "up" if r["change"] > 0 else ("down" if r["change"] < 0 else "flat")
                sign = "+" if r["change"] > 0 else ""
                st.markdown(
                    f"**{r['code']}** ({r['market']}) {r['name']}　"
                    f"<span class='{color}'>{r['price']:.2f}　{sign}{r['change']:.2f} ({sign}{r['change_pct']:.2f}%)</span>",
                    unsafe_allow_html=True
                )

# ----- 使用說明 -----
with st.expander("使用說明"):
    st.markdown("""
    1. 輸入代號後按「新增」
    2. 台股可輸入 `2330`、`00685L`、`0050` 等
    3. 美股輸入 `AAPL`、`TSLA`、`NVDA` 等
    4. 名單會自動寫進網址，**請收藏完整網址**，下次打開就會是同一組股票
    5. 按「執行查詢」取得最新股價與漲跌幅
    """)

st.caption("資料來源：Yahoo Finance｜僅供參考，不構成投資建議")
