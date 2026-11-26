"""Shared visual primitives for the mobile-first Streamlit frontend."""
import base64
from functools import lru_cache
from pathlib import Path
import streamlit as st

ASSETS_DIR = Path(__file__).resolve().parent / "assets"
MASCOT_ICON_PATH = ASSETS_DIR / "mascot_icon.png"


@lru_cache(maxsize=1)
def get_mascot_base64() -> str:
    if MASCOT_ICON_PATH.exists():
        return base64.b64encode(MASCOT_ICON_PATH.read_bytes()).decode("utf-8")
    return ""


def apply_theme():
    st.markdown(
        """
        <style>
        @import url('https://fonts.googleapis.com/css2?family=Fredoka:wght@500;600;700&family=Nunito:wght@400;500;600;700;800;900&display=swap');

        :root {
            --fresh-berry: #b8324b;
            --fresh-berry-dark: #8f2439;
            --fresh-leaf: #287c58;
            --fresh-leaf-soft: #e7f3eb;
            --fresh-cream: #fffaf3;
            --fresh-ink: #252321;
            --fresh-muted: #6d6862;
        }

        /* Typography & Global Soft Theme */
        html, body, .stApp, [data-testid="stAppViewContainer"], .block-container,
        button, input, select, textarea, optgroup, [data-baseweb], [class*="st-"] {
            font-family: 'Nunito', 'Quicksand', -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif !important;
        }

        h1, h2, h3, .fresh-brand h1, .fresh-eyebrow, .fresh-section h2, [data-testid="stMetricValue"] {
            font-family: 'Fredoka', 'Nunito', 'Quicksand', -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif !important;
        }

        .stApp {
            background: var(--fresh-cream);
            color: var(--fresh-ink);
        }
        [data-testid="stHeader"] {
            background: transparent;
        }
        .block-container {
            max-width: 760px;
            padding: 1.25rem 1rem 4rem;
        }
        .fresh-brand {
            display: flex;
            align-items: center;
            gap: 1rem;
            margin: .25rem 0 1.5rem;
        }
        .fresh-brand-avatar {
            width: 3.75rem;
            height: 3.75rem;
            object-fit: contain;
            filter: drop-shadow(0 4px 12px rgba(184, 50, 75, .16));
            transition: transform 0.25s cubic-bezier(0.34, 1.56, 0.64, 1);
            flex-shrink: 0;
        }
        .fresh-brand-avatar:hover {
            transform: scale(1.08) rotate(-3deg);
        }
        .fresh-brand-mark {
            display: grid;
            place-items: center;
            width: 3rem;
            height: 3rem;
            border-radius: 1rem;
            background: var(--fresh-berry);
            color: white;
            font-size: 1.35rem;
            box-shadow: 0 6px 16px rgba(184, 50, 75, .2);
        }
        .fresh-brand h1 {
            margin: 0;
            color: var(--fresh-ink);
            font-size: clamp(1.6rem, 6vw, 2.2rem);
            line-height: 1.15;
            letter-spacing: 0.01em;
            font-weight: 700;
        }
        .fresh-brand p, .fresh-section p {
            color: var(--fresh-muted);
            margin: .25rem 0 0;
            font-size: .95rem;
        }
        .fresh-section {
            margin: 1.5rem 0 .75rem;
        }
        .fresh-eyebrow {
            color: var(--fresh-leaf);
            font-size: clamp(1.2rem, 4vw, 1.5rem);
            font-weight: 700;
            letter-spacing: .04em;
            text-transform: uppercase;
            line-height: 1.2;
            margin-bottom: .2rem;
        }
        .fresh-section h2 {
            margin: .15rem 0 0;
            color: var(--fresh-ink);
            font-size: clamp(1.15rem, 3.5vw, 1.35rem);
            letter-spacing: 0.005em;
            font-weight: 600;
        }
        [data-testid="stTabs"] button {
            min-height: 2.8rem;
            font-weight: 700;
            font-size: .98rem;
        }
        [data-testid="stTabs"] button[aria-selected="true"] {
            color: var(--fresh-berry);
        }
        [data-testid="stTabs"] [data-baseweb="tab-highlight"] {
            background: var(--fresh-berry);
            border-radius: 3px 3px 0 0;
        }
        [data-testid="stButton"] > button,
        [data-testid="stLinkButton"] > a {
            min-height: 2.85rem;
            border-radius: 1rem;
            font-weight: 700;
            font-size: .98rem;
            border-color: var(--fresh-berry);
            box-shadow: 0 2px 6px rgba(184, 50, 75, .08);
            transition: all 0.2s ease;
        }
        [data-testid="stButton"] > button[kind="primary"] {
            background: var(--fresh-berry);
            color: white;
            box-shadow: 0 4px 12px rgba(184, 50, 75, .25);
        }
        [data-testid="stButton"] > button:hover,
        [data-testid="stLinkButton"] > a:hover {
            border-color: var(--fresh-berry-dark);
            color: var(--fresh-berry-dark);
            transform: translateY(-1px);
        }
        [data-testid="stButton"] > button[kind="primary"]:hover {
            background: var(--fresh-berry-dark);
            color: white;
        }
        [data-testid="stMetric"] {
            padding: .85rem 1.1rem;
            border: 1px solid rgba(40, 124, 88, .18);
            border-radius: 1.1rem;
            background: var(--fresh-leaf-soft);
        }
        [data-testid="stMetricLabel"] {
            color: var(--fresh-muted);
            font-weight: 600;
        }
        [data-testid="stMetricValue"] {
            color: var(--fresh-leaf);
            font-weight: 700;
        }
        [data-testid="stExpander"] {
            border-color: rgba(37, 35, 33, .14);
            border-radius: 1.1rem;
            background: rgba(255, 255, 255, .6);
        }
        [data-testid="stTextInput"] input, [data-baseweb="select"] {
            border-radius: 0.85rem !important;
        }
        @media (max-width: 480px) {
            .block-container {
                padding: .8rem .75rem 3rem;
            }
            .fresh-brand {
                margin-bottom: 1rem;
                gap: .75rem;
            }
            .fresh-brand-avatar {
                width: 3rem;
                height: 3rem;
            }
            [data-testid="stHorizontalBlock"] {
                gap: .5rem;
            }
            [data-testid="stDataFrame"] {
                font-size: .85rem;
            }
        }
        </style>
        """,
        unsafe_allow_html=True,
    )


def brand_header(title, subtitle):
    b64 = get_mascot_base64()
    if b64:
        mark_html = f'<img src="data:image/png;base64,{b64}" class="fresh-brand-avatar" alt="Crumbs mascot" />'
    else:
        mark_html = '<div class="fresh-brand-mark" aria-hidden="true">✦</div>'

    st.markdown(
        f"""
        <header class="fresh-brand">
            {mark_html}
            <div>
                <h1>{title}</h1>
                <p>{subtitle}</p>
            </div>
        </header>
        """,
        unsafe_allow_html=True,
    )


def section_header(eyebrow, title, description=None):
    description_markup = f"<p>{description}</p>" if description else ""
    st.markdown(
        f"""
        <div class="fresh-section">
            <div class="fresh-eyebrow">{eyebrow}</div>
            <h2>{title}</h2>
            {description_markup}
        </div>
        """,
        unsafe_allow_html=True,
    )
