# Crumbs

A food-delivery price tracker and receipt analyzer that compares Uber Eats and DoorDash menus, and scans uploaded receipt screenshots to find up to **37% in savings** across **2,577 menu items**. Built solo with Python, BigQuery, AWS S3, dbt, Apache Airflow, Streamlit, Docker, and Gemini API; made by Jimmy Savaryn.

**[Try Crumbs Live](https://crumbs.savaryn.me)**

## About
I built Crumbs as a solo project at HackUMass '26 to learn how industry-level data storage actually works—specifically BigQuery and AWS S3. It was my first time tackling a project this size on my own, which left understanding the entire stack up to me. By the hackathon deadline, the app was functional, but the data model wasn't optimized and frontend queries were scanning way too much data. It didn't feel complete.

A few weeks later, I went back to patch it up properly. I researched how production warehouses handle changing catalogs, learned about star schemas, and rebuilt the backend around `dim_menu_items`, `fact_menu_prices`, and a snapshot-pointer mart (`current_menus` / `mart_current_menu`). Seeing frontend pulls immediately get way faster and cheaper after designing these fct/dim tables was the first time I really felt like a Data Engineer working on a project!

## What It Does
- **Menu Price Comparison —** Compares Uber Eats and DoorDash prices side by side across 2,577 menu items (identifying up to 37% savings), filtering out ambiguous or unverified matches.
- **Receipt Screenshot Extraction —** Users can upload an order history screenshot and Gemini Vision extracts the restaurant, items, quantities, and totals into a clean user-approval review screen before saving.
- **Automated Daily Refreshes —** Pulls fresh menu snapshots every day so the Streamlit app always reads the latest approved prices.

## Data Engineering & Architecture
- **Star Schema & Snapshot-Pointer Mart (BigQuery + dbt) —** Replaced the original hackathon scan (`mart_latest_prices`) with a star schema (`dim_menu_items` and `fact_menu_prices`) paired with a whole-snapshot pointer table (`current_menus` -> `mart_current_menu`). That cut catalog query compute by **97%** and bytes scanned by **89%**, and felt incredibly satisfying to implement.
- **80% Lower Scraping Cost + S3 Replayability —** Compared raw HTML responses against full JS-rendered ZenRows fetches (`compare_fetch_modes.py`), realizing I could cut API-call credit usage by up to **80%** when menu JSON was already in the raw HTML. Immutable raw snapshots and manifests are saved in **AWS S3** so parsers can be reprocessed without spending extra credits.
- **Daily Per-Source Airflow Pipeline & dbt Quality Gates —** Automated daily price updates with an Apache Airflow DAG (`delivery_menu_ingestion` on Cloud Composer) that gives each restaurant source its own `ingest -> dbt build/test -> publish` chain. Custom dbt tests (`v2_snapshot_counts_reconcile`, `v2_snapshot_prices_valid`) block bad or empty scrapes from reaching production without stopping good ones.
- **Validated Receipt ELT Pipeline —** Receipt images are archived in S3, parsed with Gemini Vision, and enforced against **Pydantic** schemas plus duplicate detection before transactional BigQuery writes so bad LLM output can't corrupt downstream tables.
- **Containerized CI/CD —** Packaged the Streamlit frontend in **Docker** and deployed it to **Google Cloud Run** with CI/CD connected directly to this repo.

## Technologies Used
- **Warehouse & Modeling:** Google BigQuery (star schema, transactional SQL), dbt, AWS S3
- **Orchestration & Ingestion:** Apache Airflow (Google Cloud Composer), Python, ZenRows (Scraping API)
- **Receipt ELT & Validation:** Gemini Vision API, Pydantic
- **Frontend & Deployment:** Streamlit, Docker, Google Cloud Run (GitHub CI/CD)

## Lessons Learned
- **Data modeling shows up directly in cloud bills and latency.** Switching from a flat observation scan to a star schema + snapshot pointer helped me realize the standard for industry-level development; I'll never make a database again without it.
- **AI extraction needs strict guardrails.** Gemini Vision is great at reading receipt screenshots, but Pydantic validation, duplicate checks, and user confirmation are what keep misinformed rows out of the DB.
- **Save the raw data.** Keeping immutable raw HTML and manifests in S3 made it possible to test parser fixes and replay snapshots without re-scraping, which was a concept that was completely new to me.