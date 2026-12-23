-- Food-only sales, and money handed back for them, can be for a walk-in with no Hash account.
-- The rule from 20261103_imported_transactions.sql only allowed that for imported history,
-- so a sale with no known gamer was refused. Safe to run again.
BEGIN;
ALTER TABLE transactions DROP CONSTRAINT IF EXISTS transactions_import_player;
ALTER TABLE transactions ADD CONSTRAINT transactions_import_player
    CHECK (user_id IS NOT NULL OR (booking_id IS NULL AND
        (source_channel IS NOT DISTINCT FROM 'excel_import' OR booking_type IN ('meals_only', 'meal_return'))));
COMMIT;
