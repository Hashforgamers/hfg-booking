-- Member details a cafe takes when it sells a membership, a Member ID, and a
-- birthday month offer per plan. Run after 20261222_memberships.sql and BEFORE
-- deploying the booking service. Additive and repeatable.

-- % off gaming during the member's birthday month (used when higher than the
-- plan's normal gaming %). 0 = no birthday offer.
ALTER TABLE membership_plans ADD COLUMN IF NOT EXISTS birthday_discount_percent integer NOT NULL DEFAULT 0;
DO $$ BEGIN
 ALTER TABLE membership_plans ADD CONSTRAINT membership_plans_birthday_percent CHECK (birthday_discount_percent BETWEEN 0 AND 100);
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

-- One row per customer per cafe. These are the cafe's own notes: the gamer's Hash
-- account is never changed by the desk. member_code stays the same on renewal.
CREATE TABLE IF NOT EXISTS cafe_member_profiles (
 vendor_id integer NOT NULL REFERENCES vendors(id),
 user_id integer NOT NULL,
 member_code varchar(12),
 dob date,
 phone varchar(10),
 email varchar(254),
 created_at timestamptz NOT NULL DEFAULT now(),
 updated_at timestamptz NOT NULL DEFAULT now(),
 PRIMARY KEY (vendor_id, user_id),
 UNIQUE (vendor_id, member_code)
);
CREATE INDEX IF NOT EXISTS cafe_member_profiles_phone ON cafe_member_profiles (vendor_id, phone);

-- Members sold before today get their Member ID now.
INSERT INTO cafe_member_profiles(vendor_id, user_id, member_code)
SELECT m.vendor_id, m.user_id, 'HM-' || upper(substr(md5(m.vendor_id || '-' || m.user_id || '-member'), 1, 6))
FROM (SELECT DISTINCT vendor_id, user_id FROM gamer_memberships) m
ON CONFLICT DO NOTHING;
