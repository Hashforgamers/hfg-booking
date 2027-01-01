-- Per-cafe choice: let staff round off (not charge) a few extra minutes when they end a session.
-- round_off_minutes: 0 = off (default), 1-10 = the most extra minutes staff may round off.
-- Purely additive and safe to run more than once. Nothing changes until a cafe
-- switches it on in Settings > Session Timing.
-- hfg-booking (desk bill) and hfg-dashboard (PC-metered time) both read it.
BEGIN;

CREATE TABLE IF NOT EXISTS vendor_extra_time_settings (
  vendor_id integer PRIMARY KEY REFERENCES vendors(id) ON DELETE CASCADE,
  charge_extra_time boolean NOT NULL DEFAULT true,
  updated_at timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE vendor_extra_time_settings
  ADD COLUMN IF NOT EXISTS round_off_minutes smallint NOT NULL DEFAULT 0
  CONSTRAINT vendor_extra_time_round_off_range CHECK (round_off_minutes BETWEEN 0 AND 10);

COMMIT;

-- Rollback:
-- BEGIN; ALTER TABLE vendor_extra_time_settings DROP COLUMN IF EXISTS round_off_minutes; COMMIT;
