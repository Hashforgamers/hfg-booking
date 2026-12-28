-- Offers and vouchers run by the Hash team from the super admin console.
-- The offers themselves stay in app_booking_offers and vouchers, so prices, the app and the
-- cafe dashboard work exactly as before. These tables only remember what Hash created.
-- Additive and repeatable. The booking service also runs this the first time Hash creates one.
CREATE TABLE IF NOT EXISTS hash_offer_runs (
 id bigserial PRIMARY KEY,
 name varchar(60) NOT NULL,
 percent_off integer NOT NULL,
 starts_at timestamp NOT NULL,
 ends_at timestamp NOT NULL,
 created_by varchar(120) NOT NULL,
 created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS hash_offer_run_cafes (
 offer_id bigint PRIMARY KEY REFERENCES app_booking_offers(id) ON DELETE CASCADE,
 run_id bigint NOT NULL REFERENCES hash_offer_runs(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS hash_offer_run_cafes_run ON hash_offer_run_cafes (run_id);
CREATE TABLE IF NOT EXISTS hash_voucher_grants (
 voucher_id integer PRIMARY KEY REFERENCES vouchers(id) ON DELETE CASCADE,
 reason varchar(120) NOT NULL,
 created_by varchar(120) NOT NULL,
 created_at timestamptz NOT NULL DEFAULT now()
);
