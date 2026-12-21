-- Cafe memberships: monthly plans a cafe sells at the desk (e.g. Basic / Pro / Elite).
-- A member gets % off PC time, % off console/room time, % off food, and a monthly
-- allowance of free off-peak PC minutes. Amounts and percents are whole numbers.
-- Additive and repeatable.
CREATE TABLE IF NOT EXISTS membership_plans (
 id bigserial PRIMARY KEY,
 vendor_id integer NOT NULL REFERENCES vendors(id),
 name varchar(60) NOT NULL,
 price integer NOT NULL CHECK (price > 0),
 duration_days integer NOT NULL DEFAULT 30 CHECK (duration_days BETWEEN 1 AND 366),
 pc_discount_percent integer NOT NULL DEFAULT 0 CHECK (pc_discount_percent BETWEEN 0 AND 100),
 console_discount_percent integer NOT NULL DEFAULT 0 CHECK (console_discount_percent BETWEEN 0 AND 100),
 food_discount_percent integer NOT NULL DEFAULT 0 CHECK (food_discount_percent BETWEEN 0 AND 100),
 free_offpeak_minutes integer NOT NULL DEFAULT 0 CHECK (free_offpeak_minutes BETWEEN 0 AND 10080),
 perks jsonb NOT NULL DEFAULT '[]'::jsonb,
 is_featured boolean NOT NULL DEFAULT false,
 is_active boolean NOT NULL DEFAULT true,
 archived boolean NOT NULL DEFAULT false,
 sort_order integer NOT NULL DEFAULT 0,
 revision integer NOT NULL DEFAULT 1,
 created_at timestamptz NOT NULL DEFAULT now(),
 updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS membership_plans_vendor ON membership_plans (vendor_id, archived, sort_order);

-- When "off-peak" is, per cafe. A window that ends before it starts runs past midnight.
CREATE TABLE IF NOT EXISTS membership_settings (
 vendor_id integer PRIMARY KEY REFERENCES vendors(id),
 offpeak_start time NOT NULL DEFAULT '10:00',
 offpeak_end time NOT NULL DEFAULT '16:00',
 offpeak_weekdays_only boolean NOT NULL DEFAULT false,
 updated_at timestamptz NOT NULL DEFAULT now()
);

-- One row per membership sold. "plan" is a snapshot, so editing a plan never
-- changes what an existing member already paid for. ends_on is the last valid day.
CREATE TABLE IF NOT EXISTS gamer_memberships (
 id bigserial PRIMARY KEY,
 vendor_id integer NOT NULL REFERENCES vendors(id),
 user_id integer NOT NULL,
 plan_id bigint REFERENCES membership_plans(id),
 plan jsonb NOT NULL,
 starts_on date NOT NULL,
 ends_on date NOT NULL CHECK (ends_on >= starts_on),
 price integer NOT NULL CHECK (price >= 0),
 transaction_id integer UNIQUE REFERENCES transactions(id),
 mode_of_payment varchar(20) NOT NULL,
 status varchar(20) NOT NULL DEFAULT 'active',
 idempotency_key varchar(80) NOT NULL,
 staff_id text,
 staff_name text,
 created_at timestamptz NOT NULL DEFAULT now(),
 UNIQUE (vendor_id, idempotency_key)
);
CREATE INDEX IF NOT EXISTS gamer_memberships_member ON gamer_memberships (vendor_id, user_id, ends_on);

-- Free off-peak minutes used, per booking. Minutes of a cancelled booking are not counted.
CREATE TABLE IF NOT EXISTS membership_free_minutes (
 id bigserial PRIMARY KEY,
 membership_id bigint NOT NULL REFERENCES gamer_memberships(id),
 booking_id integer NOT NULL,
 minutes integer NOT NULL CHECK (minutes > 0),
 amount integer NOT NULL CHECK (amount >= 0),
 created_at timestamptz NOT NULL DEFAULT now(),
 UNIQUE (membership_id, booking_id)
);
