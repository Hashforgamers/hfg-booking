-- Per-cafe choice: charge gamers for play past their booked end, or not.
-- Purely additive and safe to run more than once. No row = extra time is charged.
-- The code works without this table (every cafe charges); the table is only
-- needed to let a cafe switch it off in Settings > Session Timing.
-- hfg-booking (desk bill) and hfg-dashboard (PC-metered time) both read it.
BEGIN;

CREATE TABLE IF NOT EXISTS vendor_extra_time_settings (
  vendor_id integer PRIMARY KEY REFERENCES vendors(id) ON DELETE CASCADE,
  charge_extra_time boolean NOT NULL DEFAULT true,
  updated_at timestamptz NOT NULL DEFAULT now()
);

COMMIT;

-- Rollback:
-- BEGIN; DROP TABLE IF EXISTS vendor_extra_time_settings; COMMIT;
