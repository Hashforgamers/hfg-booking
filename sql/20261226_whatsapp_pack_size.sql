-- WhatsApp: let super admin choose how many messages a pack holds.
-- Safe to run more than once. Existing purchases keep their 100 messages.
ALTER TABLE whatsapp_purchases DROP CONSTRAINT IF EXISTS whatsapp_purchases_credits_check;
ALTER TABLE whatsapp_purchases ADD CONSTRAINT whatsapp_purchases_credits_check CHECK (credits > 0);
