BEGIN;
-- Historical receipts can identify a player by name without a HASH user account.
ALTER TABLE transactions ALTER COLUMN user_id DROP NOT NULL;
-- Same rule as 20261224_walkin_food_sales.sql, so running this file again can't undo it.
ALTER TABLE transactions DROP CONSTRAINT IF EXISTS transactions_import_player;
ALTER TABLE transactions ADD CONSTRAINT transactions_import_player
    CHECK (user_id IS NOT NULL OR (booking_id IS NULL AND
        (source_channel IS NOT DISTINCT FROM 'excel_import' OR booking_type IN ('meals_only', 'meal_return'))));
CREATE UNIQUE INDEX IF NOT EXISTS transactions_import_source_key
    ON transactions(vendor_id, reference_id) WHERE source_channel = 'excel_import';
COMMIT;
