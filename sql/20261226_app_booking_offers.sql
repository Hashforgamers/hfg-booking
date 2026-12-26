-- App-only offers: a percentage off gaming slots booked in the Hash mobile app.
-- Walk-in, kiosk and website prices never read this table (unlike console_pricing_offers).
-- Times are India time, stored without a zone like console_pricing_offers. Additive and repeatable.
CREATE TABLE IF NOT EXISTS app_booking_offers (
 id bigserial PRIMARY KEY,
 vendor_id integer NOT NULL REFERENCES vendors(id),
 name varchar(60) NOT NULL,
 percent_off integer NOT NULL CHECK (percent_off BETWEEN 1 AND 90),
 starts_at timestamp NOT NULL,
 ends_at timestamp NOT NULL CHECK (ends_at > starts_at),
 created_at timestamptz NOT NULL DEFAULT now(),
 ended_at timestamptz
);
CREATE INDEX IF NOT EXISTS app_booking_offers_vendor ON app_booking_offers (vendor_id, ends_at);
