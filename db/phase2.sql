-- Phase 2 Migration: Prescription OCR State & 24-Hour Digital Price-Lock Vouchers

CREATE TABLE IF NOT EXISTS prescriptions (
    id                  UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    patient_ref         VARCHAR(100) NOT NULL DEFAULT 'guest-patient',
    encrypted_image_key TEXT,
    raw_ocr_text        TEXT         NOT NULL,
    ocr_mode            VARCHAR(30)  NOT NULL DEFAULT 'TEXT_PARSE',
    ocr_status          VARCHAR(20)  NOT NULL CHECK (ocr_status IN ('PENDING', 'PARSED', 'USER_CONFIRMED', 'FAILED')),
    parsed_items        JSONB        NOT NULL DEFAULT '[]'::jsonb,
    created_at          TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    expires_at          TIMESTAMPTZ  NOT NULL DEFAULT (NOW() + INTERVAL '30 days')
);

CREATE TABLE IF NOT EXISTS price_lock_vouchers (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    voucher_code    VARCHAR(20)   NOT NULL UNIQUE,
    patient_ref     VARCHAR(100)  NOT NULL DEFAULT 'guest-patient',
    pharmacy_id     UUID          NOT NULL REFERENCES pharmacies(id) ON DELETE CASCADE,
    prescription_id UUID          REFERENCES prescriptions(id) ON DELETE SET NULL,
    locked_items    JSONB         NOT NULL,
    locked_total    NUMERIC(10,2) NOT NULL CHECK (locked_total > 0),
    status          VARCHAR(20)   NOT NULL CHECK (status IN ('ACTIVE', 'REDEEMED', 'EXPIRED', 'DISPUTED')),
    created_at      TIMESTAMPTZ   NOT NULL DEFAULT NOW(),
    expires_at      TIMESTAMPTZ   NOT NULL DEFAULT (NOW() + INTERVAL '24 hours'),
    redeemed_at     TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_vouchers_code       ON price_lock_vouchers (voucher_code);
CREATE INDEX IF NOT EXISTS idx_vouchers_pharmacy   ON price_lock_vouchers (pharmacy_id, status);
CREATE INDEX IF NOT EXISTS idx_vouchers_expires_at ON price_lock_vouchers (expires_at);
CREATE INDEX IF NOT EXISTS idx_rx_expires_at       ON prescriptions (expires_at);