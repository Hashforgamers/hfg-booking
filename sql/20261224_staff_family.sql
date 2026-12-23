-- Family of the owner or staff playing at the cafe, billed to that employee.
-- staff_family_members: who the family is. staff_family_accounts: the gamer whose
-- Gamer credit account the employee pays from. staff_family_bookings: which bookings
-- were theirs, with names kept as they were on the day. Additive and repeatable.
CREATE TABLE IF NOT EXISTS staff_family_members (
 id bigserial PRIMARY KEY,
 vendor_id integer NOT NULL REFERENCES vendors(id) ON DELETE CASCADE,
 staff_id integer NOT NULL,
 name varchar(80) NOT NULL,
 relation varchar(20) NOT NULL,
 user_id integer NOT NULL,
 is_active boolean NOT NULL DEFAULT true,
 created_by_staff_id text,
 created_by_staff_name text,
 created_at timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS staff_family_members_one_name
 ON staff_family_members (vendor_id, staff_id, lower(name)) WHERE is_active;

CREATE TABLE IF NOT EXISTS staff_family_accounts (
 vendor_id integer NOT NULL REFERENCES vendors(id) ON DELETE CASCADE,
 staff_id integer NOT NULL,
 user_id integer NOT NULL,
 PRIMARY KEY (vendor_id, staff_id)
);

CREATE TABLE IF NOT EXISTS staff_family_bookings (
 booking_id integer PRIMARY KEY REFERENCES bookings(id) ON DELETE CASCADE,
 vendor_id integer NOT NULL REFERENCES vendors(id) ON DELETE CASCADE,
 staff_id integer NOT NULL,
 staff_name varchar(120) NOT NULL,
 staff_role varchar(32),
 member_id bigint NOT NULL,
 member_name varchar(80) NOT NULL,
 relation varchar(20) NOT NULL,
 credit_user_id integer NOT NULL,
 created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS staff_family_bookings_vendor ON staff_family_bookings (vendor_id, staff_id);
