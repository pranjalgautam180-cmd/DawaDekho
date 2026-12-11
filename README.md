# RxPrice — Hyperlocal Prescription Price Transparency Platform

RxPrice addresses the 30–50% retail price spread on identical prescription medicines across neighboring pharmacies. It normalizes drugs by active salt, strength, release type, and per-unit cost so patients can compare verified local prices, lock counter rates for 24 hours, and optimize multi-drug chronic prescriptions before visiting a store.

## Features
- **Phase 1 — Hyperlocal Discovery:** PostgreSQL `pg_trgm` typo-tolerant search, PostGIS radius ranking with 3-tier fallback pricing (`MERCHANT_PORTAL`, `ESTIMATED_STORE_DISCOUNT`, `CROWDSOURCED`), bioequivalent generic comparisons, and merchant license verification.
- **Phase 2 — OCR & 24h Price Locks:** Human-in-the-loop prescription parsing, staleness flags, and atomic `RX-XXXXXX` counter vouchers that block expired or duplicate redemptions.
- **Phase 3 — Multi-Drug Basket Optimizer:** Compares the lowest single-store bill against the optimal split-pharmacy route using a configurable savings threshold, logging anonymized demand to `local_demand_logs`.

## Tech Stack
- **API:** Python, FastAPI, Pydantic v2, `psycopg` v3 (`AsyncConnectionPool`)
- **Database:** PostgreSQL 16 + PostGIS 3.4 + `pg_trgm`
- **UI:** Mobile-first HTML + Tailwind CSS (Patient Finder, Scan Rx, Basket Optimizer, Merchant Portal)
- **Infra & Tests:** Docker Compose, `pytest`, `httpx`

## Quickstart (Windows PowerShell)
1. Copy env template: `Copy-Item .env.example .env`
2. Boot auto-seeded PostGIS on port 5433: `docker compose up -d`
3. Set up virtual environment: `python -m venv .venv` then `.\.venv\Scripts\Activate.ps1`
4. Install packages: `pip install -r requirements-dev.txt`
5. Start FastAPI: `python -m uvicorn app.main:app --reload`
6. Run integration tests: `.\.venv\Scripts\python.exe -m pytest`

- **Web App:** http://127.0.0.1:8000/
- **Swagger Docs:** http://127.0.0.1:8000/docs

## Key Endpoints
| Method | Endpoint | Purpose |
| :--- | :--- | :--- |
| GET | `/api/v1/drugs/search` | Typo-tolerant brand and salt search |
| GET | `/api/v1/drugs/{drug_id}/alternatives` | Identical-salt bioequivalent alternatives |
| GET | `/api/v1/prices/compare` | PostGIS radius comparison with 3-tier fallback |
| POST | `/api/v1/pharmacies` | Register pharmacy (pending verification) |
| PATCH | `/api/v1/pharmacies/{id}/verify` | Admin license approval |
| PUT | `/api/v1/pharmacies/{id}/prices` | Push exact SKU price override |
| POST | `/api/v1/prescriptions/parse` | Extract and match prescription lines |
| PATCH | `/api/v1/prescriptions/{id}/confirm` | Confirm extracted medicines |
| POST | `/api/v1/vouchers` | Generate 24-hour `RX-XXXXXX` price-lock voucher |
| POST | `/api/v1/vouchers/{code}/redeem` | Atomic merchant voucher redemption |
| POST | `/api/v1/baskets/optimize` | Single-store vs. split-pharmacy optimization |