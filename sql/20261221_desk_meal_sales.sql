-- Food and drinks sold at the desk to a customer who is not playing.
-- Each sale has one transactions row (booking_type 'meals_only', no booking)
-- and the items here. Amounts are whole rupees. Additive and repeatable.
CREATE TABLE IF NOT EXISTS desk_meal_sales (
 id bigserial PRIMARY KEY,
 vendor_id integer NOT NULL REFERENCES vendors(id),
 transaction_id integer NOT NULL UNIQUE REFERENCES transactions(id),
 user_id integer,
 customer_name varchar(120) NOT NULL,
 customer_phone varchar(20),
 items jsonb NOT NULL,
 subtotal integer NOT NULL CHECK (subtotal > 0),
 discount integer NOT NULL DEFAULT 0 CHECK (discount >= 0 AND discount <= subtotal),
 total integer NOT NULL CHECK (total >= 0),
 mode_of_payment varchar(20) NOT NULL,
 idempotency_key varchar(80) NOT NULL,
 staff_id text,
 staff_name text,
 created_at timestamptz NOT NULL DEFAULT now(),
 UNIQUE (vendor_id, idempotency_key)
);
CREATE INDEX IF NOT EXISTS desk_meal_sales_vendor_created ON desk_meal_sales (vendor_id, created_at DESC);
