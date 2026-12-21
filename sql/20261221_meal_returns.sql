-- Returns of food, drinks and other extras (e.g. 5 Coke ordered, 1 handed back).
-- booking_extra_services.quantity / total_price become the net (kept) amount, so every
-- existing reader of those columns (bill, reports, analytics) sees the net figure;
-- returned_quantity keeps what was handed back. meal_returns is the audit log, one row
-- per returned line. Run after 20261221_desk_meal_sales.sql. Additive and repeatable.
ALTER TABLE booking_extra_services
 ADD COLUMN IF NOT EXISTS returned_quantity integer NOT NULL DEFAULT 0;

CREATE TABLE IF NOT EXISTS meal_returns (
 id bigserial PRIMARY KEY,
 vendor_id integer NOT NULL REFERENCES vendors(id),
 booking_id integer REFERENCES bookings(id),
 booking_extra_service_id integer REFERENCES booking_extra_services(id),
 meal_sale_id bigint REFERENCES desk_meal_sales(id),
 menu_item_id integer,
 item_name varchar(255),
 quantity integer NOT NULL CHECK (quantity > 0),
 unit_price numeric(10, 2) NOT NULL DEFAULT 0,
 amount integer NOT NULL CHECK (amount >= 0),
 -- whole rupees taken off an unpaid bill, and whole rupees handed back for a paid one
 bill_reduced integer NOT NULL DEFAULT 0,
 refunded integer NOT NULL DEFAULT 0,
 refund_transaction_id integer REFERENCES transactions(id),
 refund_mode varchar(20),
 restocked boolean NOT NULL DEFAULT false,
 reason varchar(200),
 idempotency_key varchar(80),
 staff_id text,
 staff_name text,
 created_at timestamptz NOT NULL DEFAULT now(),
 CHECK (booking_id IS NOT NULL OR meal_sale_id IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS meal_returns_booking ON meal_returns (booking_id) WHERE booking_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS meal_returns_sale ON meal_returns (meal_sale_id) WHERE meal_sale_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS meal_returns_vendor_key ON meal_returns (vendor_id, idempotency_key);
CREATE INDEX IF NOT EXISTS meal_returns_refund_tx ON meal_returns (refund_transaction_id) WHERE refund_transaction_id IS NOT NULL;
