-- WhatsApp: Hash-managed message templates (hfg-booking feature/whatsapp-simple).
-- Safe to run more than once.
CREATE TABLE IF NOT EXISTS whatsapp_template_status (
 kind text PRIMARY KEY,
 template text NOT NULL,
 language text NOT NULL,
 status text NOT NULL,
 detail text,
 checked_at timestamptz NOT NULL DEFAULT now()
);
-- Cafes that already hold credits start on the default booking updates. Cafes with saved
-- settings keep exactly what they chose.
INSERT INTO whatsapp_cafe_settings(vendor_id)
SELECT vendor_id FROM whatsapp_wallet WHERE credits>0
ON CONFLICT(vendor_id) DO NOTHING;

-- One-click campaigns from the Gamers page.
CREATE TABLE IF NOT EXISTS whatsapp_campaigns (
 id uuid PRIMARY KEY,
 vendor_id integer NOT NULL REFERENCES vendors(id),
 name text NOT NULL,
 message text NOT NULL,
 audience text NOT NULL DEFAULT '',
 total integer NOT NULL DEFAULT 0,
 queued integer NOT NULL DEFAULT 0,
 skipped jsonb NOT NULL DEFAULT '{}'::jsonb,
 actor text NOT NULL,
 created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS whatsapp_campaigns_vendor ON whatsapp_campaigns(vendor_id, created_at DESC);
ALTER TABLE whatsapp_outbox ADD COLUMN IF NOT EXISTS campaign_id uuid;
CREATE INDEX IF NOT EXISTS whatsapp_outbox_campaign ON whatsapp_outbox(campaign_id) WHERE campaign_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS whatsapp_outbox_recent_promotions ON whatsapp_outbox(vendor_id, recipient, created_at) WHERE purpose = 'promotions';

-- Numbers WhatsApp reported as unreachable (error 131026 and similar). Skipped for 30 days
-- so cafes do not spend credits on them.
CREATE TABLE IF NOT EXISTS whatsapp_undeliverable (
 recipient varchar(15) PRIMARY KEY,
 reason text NOT NULL,
 created_at timestamptz NOT NULL DEFAULT now()
);
