-- Phase 3 Migration: Anonymized Local Demand Logs & Cross-Store Competitive SKU Overrides

CREATE TABLE IF NOT EXISTS local_demand_logs (
    id                UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    drug_ids          UUID[]        NOT NULL,
    item_count        INT           NOT NULL,
    search_location   GEOGRAPHY(POINT, 4326) NOT NULL,
    radius_km         NUMERIC(5,2)  NOT NULL,
    best_single_total NUMERIC(10,2),
    best_split_total  NUMERIC(10,2),
    recommendation    VARCHAR(30)   NOT NULL,
    created_at        TIMESTAMPTZ   NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_demand_geo        ON local_demand_logs USING GIST (search_location);
CREATE INDEX IF NOT EXISTS idx_demand_created_at ON local_demand_logs (created_at DESC);

-- Seed competitive SKU promos at Shree Balaji Chemist so a 3-drug chronic Rx
-- demonstrates real Single-Store vs. Split-Pharmacy optimization in Gomti Nagar:
--   * Arogya Jan Seva wins on Telma 40 (₹193 vs ₹227.80)
--   * Shree Balaji Chemist wins on Glycomet-SR 500 (₹28 vs ₹37.44) and Atorva 10 (₹62 vs ₹81.90)
INSERT INTO pharmacy_prices
    (pharmacy_id, drug_id, net_price, pack_size_ref, stock_status, data_source, verified_at)
VALUES
    ('30000000-0000-0000-0000-000000000002', '20000000-0000-0000-0000-000000000001',
     28.00, 20, 'IN_STOCK', 'MERCHANT_PORTAL', NOW() - INTERVAL '2 hours'),
    ('30000000-0000-0000-0000-000000000002', '20000000-0000-0000-0000-000000000003',
     62.00, 15, 'IN_STOCK', 'MERCHANT_PORTAL', NOW() - INTERVAL '2 hours')
ON CONFLICT (pharmacy_id, drug_id)
DO UPDATE SET
    net_price    = EXCLUDED.net_price,
    stock_status = EXCLUDED.stock_status,
    data_source  = EXCLUDED.data_source,
    verified_at  = NOW();