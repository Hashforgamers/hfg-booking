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
