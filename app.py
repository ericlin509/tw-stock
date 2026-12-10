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
    return code.strip