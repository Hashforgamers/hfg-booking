-- How many stations of a console type the Hash app and hashforgamers.com may book at once.
-- Purely additive and safe to run more than once. No row = all of them.
-- The code works without this table (everything is offered online); the table is only
-- needed to let a cafe choose fewer in Settings > Stations open for booking.
BEGIN;

CREATE TABLE IF NOT EXISTS online_console_limits (
  vendor_id integer NOT NULL REFERENCES vendors(id) ON DELETE CASCADE,
  available_game_id integer NOT NULL REFERENCES available_games(id) ON DELETE CASCADE,
  max_units integer NOT NULL CHECK (max_units >= 0),
  updated_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (vendor_id, available_game_id)
);

COMMIT;

-- Rollback:
-- BEGIN; DROP TABLE IF EXISTS online_console_limits; COMMIT;
