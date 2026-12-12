-- Reserve & Order Migration (Click-and-Collect / Pay on Delivery)

CREATE TABLE IF NOT EXISTS orders (
    id                UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    order_code        VARCHAR(16)  NOT NULL UNIQUE,
    pharmacy_id       UUID         NOT NULL REFERENCES pharmacies(id) ON DELETE CASCADE,
    prescription_id   UUID         REFERENCES prescriptions(id) ON DELETE SET NULL,
    patient_name      VARCHAR(120) NOT NULL,
    patient_phone     VARCHAR(20)  NOT NULL,
    fulfillment_type  VARCHAR(20)  NOT NULL CHECK (fulfillment_type IN ('PICKUP', 'DELIVERY')),
    delivery_address  TEXT,
    status            VARCHAR(30)  NOT NULL DEFAULT 'PLACED'
                      CHECK (status IN ('PLACED', 'PHARMACIST_APPROVED', 'READY_FOR_PICKUP', 'OUT_FOR_DELIVERY', 'COMPLETED', 'REJECTED')),
    pharmacist_note   TEXT,
    total_mrp         NUMERIC(10, 2) NOT NULL,
    total_payable     NUMERIC(10, 2) NOT NULL,
    total_savings     NUMERIC(10, 2) NOT NULL,
    created_at        TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    updated_at        TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS order_items (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    order_id    UUID           NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    drug_id     UUID           NOT NULL REFERENCES drugs_master(id),
    quantity    INT            NOT NULL CHECK (quantity >= 1),
    unit_mrp    NUMERIC(10, 2) NOT NULL,
    unit_price  NUMERIC(10, 2) NOT NULL,
    line_total  NUMERIC(10, 2) NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_orders_pharmacy_status ON orders (pharmacy_id, status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_orders_code ON orders (order_code);
CREATE INDEX IF NOT EXISTS idx_order_items_order ON order_items (order_id);