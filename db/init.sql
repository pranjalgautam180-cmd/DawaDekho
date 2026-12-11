CREATE EXTENSION IF NOT EXISTS postgis;
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE EXTENSION IF NOT EXISTS pgcrypto;

-- 1. Active pharmaceutical ingredients (salts)
CREATE TABLE IF NOT EXISTS salts (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    canonical_name  VARCHAR(255) NOT NULL UNIQUE,
    therapeutic_cls VARCHAR(150) NOT NULL
);

-- 2. Master normalized drug catalog
CREATE TABLE IF NOT EXISTS drugs_master (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    salt_id         UUID NOT NULL REFERENCES salts(id),
    brand_name      VARCHAR(255) NOT NULL,
    manufacturer    VARCHAR(255) NOT NULL,
    dosage_form     VARCHAR(50)  NOT NULL,
    strength        VARCHAR(50)  NOT NULL,
    release_type    VARCHAR(20)  NOT NULL DEFAULT 'IR',
    pack_size       NUMERIC(10,2) NOT NULL CHECK (pack_size > 0),
    unit_type       VARCHAR(20)  NOT NULL,
    list_price_mrp  NUMERIC(10,2) NOT NULL CHECK (list_price_mrp > 0),
    is_generic      BOOLEAN      NOT NULL DEFAULT FALSE,
    requires_rx     BOOLEAN      NOT NULL DEFAULT TRUE,
    created_at      TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);

-- 3. Licensed neighborhood pharmacies
CREATE TABLE IF NOT EXISTS pharmacies (
    id                UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name              VARCHAR(255) NOT NULL,
    chain_name        VARCHAR(150),
    license_number    VARCHAR(100) NOT NULL UNIQUE,
    phone             VARCHAR(25)  NOT NULL,
    is_verified       BOOLEAN      NOT NULL DEFAULT FALSE,
    is_partner        BOOLEAN      NOT NULL DEFAULT FALSE,
    base_discount_pct NUMERIC(5,2) NOT NULL DEFAULT 0.00 CHECK (base_discount_pct BETWEEN 0 AND 90),
    location          GEOGRAPHY(POINT, 4326) NOT NULL,
    address_line      TEXT         NOT NULL,
    operating_hours   JSONB        DEFAULT '{}'::jsonb,
    reliability_score NUMERIC(3,2) NOT NULL DEFAULT 5.00,
    created_at        TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);

-- 4. Store-level SKU overrides & crowdsourced chain benchmarks
CREATE TABLE IF NOT EXISTS pharmacy_prices (
    id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    pharmacy_id   UUID NOT NULL REFERENCES pharmacies(id) ON DELETE CASCADE,
    drug_id       UUID NOT NULL REFERENCES drugs_master(id) ON DELETE CASCADE,
    net_price     NUMERIC(10,2) NOT NULL CHECK (net_price > 0),
    pack_size_ref NUMERIC(10,2) NOT NULL CHECK (pack_size_ref > 0),
    unit_price    NUMERIC(10,4) GENERATED ALWAYS AS (net_price / NULLIF(pack_size_ref, 0)) STORED,
    stock_status  VARCHAR(20) NOT NULL CHECK (stock_status IN ('IN_STOCK', 'LOW_STOCK', 'OUT_OF_STOCK', 'UNKNOWN')),
    data_source   VARCHAR(20) NOT NULL CHECK (data_source IN ('POS_API', 'MERCHANT_PORTAL', 'CROWDSOURCED')),
    verified_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (pharmacy_id, drug_id)
);

-- Performance indexes
CREATE INDEX IF NOT EXISTS idx_pharmacies_geo      ON pharmacies USING GIST (location);
CREATE INDEX IF NOT EXISTS idx_prices_drug_net     ON pharmacy_prices (drug_id, net_price ASC);
CREATE INDEX IF NOT EXISTS idx_prices_verified_at  ON pharmacy_prices (verified_at DESC);
CREATE INDEX IF NOT EXISTS idx_drugs_brand_trgm    ON drugs_master USING GIN (brand_name gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_salts_name_trgm     ON salts USING GIN (canonical_name gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_drugs_bioequiv      ON drugs_master (salt_id, strength, dosage_form, release_type);

-- =========================================================
-- SEED DATA (Pilot Micro-Market: Gomti Nagar, Lucknow)
-- =========================================================

INSERT INTO salts (id, canonical_name, therapeutic_cls) VALUES
    ('10000000-0000-0000-0000-000000000001', 'Metformin Hydrochloride', 'Antidiabetic'),
    ('10000000-0000-0000-0000-000000000002', 'Atorvastatin',            'Lipid Lowering'),
    ('10000000-0000-0000-0000-000000000003', 'Telmisartan',             'Antihypertensive')
ON CONFLICT (canonical_name) DO NOTHING;

INSERT INTO drugs_master
    (id, salt_id, brand_name, manufacturer, dosage_form, strength, release_type, pack_size, unit_type, list_price_mrp, is_generic)
VALUES
    ('20000000-0000-0000-0000-000000000001', '10000000-0000-0000-0000-000000000001',
     'Glycomet-SR 500', 'USV Pvt Ltd', 'Tablet', '500 mg', 'SR', 20, 'tablet', 48.00, FALSE),
    ('20000000-0000-0000-0000-000000000002', '10000000-0000-0000-0000-000000000001',
     'Metformin SR 500 (Generic)', 'Jan Aushadhi', 'Tablet', '500 mg', 'SR', 10, 'tablet', 11.00, TRUE),
    ('20000000-0000-0000-0000-000000000003', '10000000-0000-0000-0000-000000000002',
     'Atorva 10', 'Zydus Cadila', 'Tablet', '10 mg', 'IR', 15, 'tablet', 105.00, FALSE),
    ('20000000-0000-0000-0000-000000000004', '10000000-0000-0000-0000-000000000002',
     'Lipikind 10', 'Mankind Pharma', 'Tablet', '10 mg', 'IR', 10, 'tablet', 42.00, FALSE),
    ('20000000-0000-0000-0000-000000000005', '10000000-0000-0000-0000-000000000003',
     'Telma 40', 'Glenmark', 'Tablet', '40 mg', 'IR', 30, 'tablet', 268.00, FALSE)
ON CONFLICT (id) DO NOTHING;

INSERT INTO pharmacies
    (id, name, chain_name, license_number, phone, is_verified, is_partner, base_discount_pct, location, address_line)
VALUES
    ('30000000-0000-0000-0000-000000000001', 'Arogya Jan Seva Medical', NULL,
     'UP-LKO-20B-10421', '+91-9839001122', TRUE, TRUE, 22.00,
     ST_SetSRID(ST_MakePoint(81.0012, 26.8542), 4326)::geography,
     'Shop 14, Patrakarpuram Crossing, Gomti Nagar'),
    ('30000000-0000-0000-0000-000000000002', 'Shree Balaji Chemist', NULL,
     'UP-LKO-20B-10894', '+91-9839003344', TRUE, TRUE, 15.00,
     ST_SetSRID(ST_MakePoint(80.9965, 26.8510), 4326)::geography,
     'B-2/44, Vishal Khand, Gomti Nagar'),
    ('30000000-0000-0000-0000-000000000003', 'MetroPlus Pharmacy Chain - Vibhuti Khand', 'MetroPlus',
     'UP-LKO-20B-20911', '+91-5224005566', TRUE, FALSE, 0.00,
     ST_SetSRID(ST_MakePoint(81.0058, 26.8615), 4326)::geography,
     'Ground Floor, Summit Road, Vibhuti Khand')
ON CONFLICT (license_number) DO NOTHING;

INSERT INTO pharmacy_prices
    (pharmacy_id, drug_id, net_price, pack_size_ref, stock_status, data_source, verified_at)
VALUES
    ('30000000-0000-0000-0000-000000000001', '20000000-0000-0000-0000-000000000005',
     193.00, 30, 'IN_STOCK', 'MERCHANT_PORTAL', NOW() - INTERVAL '4 hours'),
    ('30000000-0000-0000-0000-000000000003', '20000000-0000-0000-0000-000000000005',
     268.00, 30, 'UNKNOWN', 'CROWDSOURCED', NOW() - INTERVAL '2 days'),
    ('30000000-0000-0000-0000-000000000003', '20000000-0000-0000-0000-000000000003',
     99.75, 15, 'UNKNOWN', 'CROWDSOURCED', NOW() - INTERVAL '1 day')
ON CONFLICT (pharmacy_id, drug_id) DO NOTHING;