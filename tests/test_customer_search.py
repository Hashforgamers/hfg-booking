import unittest
from sqlalchemy import create_engine, text
from services import cafe_gamers, walkin_gamers
from services.customer_search import search_booked_customers


class CustomerSearchTests(unittest.TestCase):
    def setUp(self):
        cafe_gamers._ready = False  # each test has its own database
        walkin_gamers._known_tables.clear()
        self.engine = create_engine('sqlite://')
        self.addCleanup(self.engine.dispose)
        self.db = self.engine.connect()
        self.addCleanup(self.db.close)
        for sql in (
            'CREATE TABLE users (id INTEGER, name TEXT)',
            'CREATE TABLE contact_info (parent_id INTEGER, parent_type TEXT, phone TEXT, email TEXT)',
            'CREATE TABLE transactions (id INTEGER, vendor_id INTEGER, user_id INTEGER, booking_id INTEGER)',
            'CREATE TABLE booking_squad_members (booking_id INTEGER, member_user_id INTEGER)',
            'CREATE TABLE monthly_credit_accounts (id INTEGER, vendor_id INTEGER, user_id INTEGER, '
            'customer_name TEXT, phone_number TEXT, whatsapp_number TEXT, email TEXT)',
            "INSERT INTO users VALUES (1, 'Old Customer'), (2, 'Recent Customer'), (3, 'Other Cafe'), (4, 'Old_Customer')",
            "INSERT INTO contact_info VALUES (1, 'user', '8989785456', 'old@example.com'), (2, 'user', '1234567890', NULL)",
            'INSERT INTO transactions (id, vendor_id, user_id) VALUES (1, 7, 1), (2, 8, 3), (3, 7, 4)',
        ):
            self.db.execute(text(sql))
        self.db.execute(text('INSERT INTO transactions (id, vendor_id, user_id) VALUES (:id, 7, 2)'), [{'id': i} for i in range(10, 1010)])

    def _add_credit_gamer(self):
        # A gamer the cafe opened a credit account for before their first booking.
        self.db.execute(text("INSERT INTO users VALUES (5000, 'Credit Gamer'), (5001, 'Elsewhere Credit')"))
        self.db.execute(text("INSERT INTO contact_info VALUES (5000, 'user', '7000011111', 'credit@example.com')"))
        self.db.execute(text(
            "INSERT INTO monthly_credit_accounts VALUES "
            "(1, 7, 5000, 'Rahul Credit', '7000011111', '7000022222', 'credit@example.com'), "
            "(2, 8, 5001, 'Elsewhere Credit', '9000000000', NULL, NULL)"
        ))

    def test_finds_customer_older_than_recent_transaction_window(self):
        for field, query in [('name', 'old c'), ('phone', '8989'), ('email', 'OLD@')]:
            self.assertEqual([r['id'] for r in search_booked_customers(self.db, 7, query, field, 8)], [1])

    def test_vendor_scope_and_duplicates(self):
        self.assertEqual([r['id'] for r in search_booked_customers(self.db, 7, '', 'all', 8)], [4, 2, 1])
        self.assertEqual(search_booked_customers(self.db, 7, 'Other', 'name', 8), [])

    def test_literal_wildcard_and_bounded_results(self):
        self.assertEqual([r['id'] for r in search_booked_customers(self.db, 7, 'Old_', 'name', 8)], [4])
        self.assertEqual(len(search_booked_customers(self.db, 7, '', 'name', 1)), 1)

    def test_friend_on_someone_elses_booking_is_found(self):
        # Customer 1 paid for booking 50; the friend has no transaction of their own.
        self.db.execute(text("INSERT INTO users VALUES (7818, 'Sanskaar Sr')"))
        self.db.execute(text("INSERT INTO contact_info VALUES (7818, 'user', '9800000001', NULL)"))
        self.db.execute(text('INSERT INTO transactions VALUES (50, 7, 1, 50), (51, 7, 1, 50)'))
        self.db.execute(text('INSERT INTO booking_squad_members VALUES (50, 1), (50, 7818)'))
        for field, query in [('all', 'Sans'), ('name', 'sr'), ('phone', '98000')]:
            self.assertEqual([r['id'] for r in search_booked_customers(self.db, 7, query, field, 8)], [7818], (field, query))
        self.assertEqual(search_booked_customers(self.db, 8, 'Sans', 'all', 8), [])
        self.assertTrue(cafe_gamers.is_cafe_gamer(self.db, 7, 7818))
        self.assertFalse(cafe_gamers.is_cafe_gamer(self.db, 8, 7818))

    def test_credit_account_gamer_without_bookings_is_found(self):
        self._add_credit_gamer()
        for field, query in [('name', 'cred'), ('phone', '70000'), ('email', 'credit@'), ('all', 'Credit G')]:
            self.assertEqual([r['id'] for r in search_booked_customers(self.db, 7, query, field, 8)], [5000], (field, query))

    def test_credit_account_name_and_whatsapp_match(self):
        self._add_credit_gamer()
        self.assertEqual([r['id'] for r in search_booked_customers(self.db, 7, 'rahul', 'name', 8)], [5000])
        self.assertEqual([r['id'] for r in search_booked_customers(self.db, 7, '7000022', 'phone', 8)], [5000])

    def test_credit_account_at_other_cafe_is_not_found(self):
        self._add_credit_gamer()
        self.assertEqual(search_booked_customers(self.db, 7, 'Elsewhere', 'name', 8), [])
        self.assertEqual([r['id'] for r in search_booked_customers(self.db, 7, '', 'all', 8)], [5000, 4, 2, 1])

    def test_gamer_saved_at_the_desk_without_bookings_is_found(self):
        self.db.execute(text('CREATE TABLE cafe_member_profiles (vendor_id INTEGER, user_id INTEGER, phone TEXT, email TEXT)'))
        self.db.execute(text("INSERT INTO users VALUES (6000, 'Saved Gamer')"))
        self.db.execute(text("INSERT INTO cafe_member_profiles VALUES (7, 6000, '9820011223', NULL)"))
        for field, query in [('name', 'saved'), ('phone', '98200'), ('all', '98200')]:
            self.assertEqual([r['id'] for r in search_booked_customers(self.db, 7, query, field, 8)], [6000], (field, query))
        self.assertEqual(search_booked_customers(self.db, 8, 'saved', 'name', 8), [])
    def test_surname_and_number_saved_with_country_code(self):
        self.db.execute(text("INSERT INTO users VALUES (6000, 'Arun Sharma')"))
        self.db.execute(text("INSERT INTO contact_info VALUES (6000, 'user', '+919811122233', NULL)"))
        self.db.execute(text('INSERT INTO transactions (id, vendor_id, user_id) VALUES (6000, 7, 6000)'))
        for field, query in [('name', 'sharma'), ('all', 'Sharma'), ('phone', '98111'), ('all', '98111'), ('phone', '+9198111')]:
            self.assertEqual([r['id'] for r in search_booked_customers(self.db, 7, query, field, 8)], [6000], (field, query))
        self.assertEqual(search_booked_customers(self.db, 7, 'harma', 'name', 8), [])

    def _add_walkins(self):
        self.db.execute(text("INSERT INTO users VALUES (7500, 'Bhanu'), (7639, 'bhanu'), (7641, 'Bhanu'), "
                             "(7642, 'Bhanu'), (7700, 'Bhanu')"))
        self.db.execute(text("INSERT INTO contact_info VALUES (7500, 'user', NULL, NULL), (7639, 'user', 'nophone-ab', "
                             "'noemail_ab@hash.local'), (7641, 'user', NULL, NULL), (7642, 'user', '9876501234', NULL), "
                             "(7700, 'user', NULL, NULL)"))
        self.db.execute(text('INSERT INTO transactions (id, vendor_id, user_id) VALUES (1, 7, 7500), (2, 7, 7639), (3, 7, 7641), (4, 7, 7642), (5, 8, 7700)'))

    def test_a_walkin_known_only_by_name_is_shown_once(self):
        self._add_walkins()
        # The one with a phone stays separate; the other cafe's Bhanu is never shown.
        self.assertEqual([r['id'] for r in search_booked_customers(self.db, 7, 'bha', 'name', 8)], [7642, 7641])
        self.assertEqual([r['id'] for r in search_booked_customers(self.db, 7, '', 'all', 3)], [7642, 7641, 4])

    def test_booking_by_name_reuses_the_walkin_search_shows(self):
        self._add_walkins()
        self.assertEqual(walkin_gamers.find_walkin(self.db, 7, ' BHANU '), 7641)
        self.assertEqual(walkin_gamers.find_walkin(self.db, 8, 'Bhanu'), 7700)
        for name in ('Bhan', '', 'Recent Customer'):  # part of a name, no name, a gamer with a phone
            self.assertIsNone(walkin_gamers.find_walkin(self.db, 7, name), name)

    def test_a_walkin_with_a_credit_account_is_never_matched_or_hidden(self):
        self._add_walkins()
        self.db.execute(text("INSERT INTO monthly_credit_accounts VALUES (1, 7, 7641, 'Bhanu', NULL, NULL, NULL)"))
        self.assertEqual(walkin_gamers.find_walkin(self.db, 7, 'Bhanu'), 7639)
        self.assertEqual([r['id'] for r in search_booked_customers(self.db, 7, 'bhanu', 'name', 8)], [7642, 7641, 7639])

    def test_a_kid_account_or_wallet_balance_is_never_matched_by_name(self):
        self._add_walkins()
        self.db.execute(text('CREATE TABLE cafe_managed_accounts (vendor_id INTEGER, user_id INTEGER)'))
        self.db.execute(text('CREATE TABLE cafe_wallets (vendor_id INTEGER, user_id INTEGER, balance INTEGER, reserved INTEGER)'))
        self.db.execute(text('INSERT INTO cafe_managed_accounts VALUES (7, 7641)'))
        self.db.execute(text('INSERT INTO cafe_wallets VALUES (7, 7639, 5000, 0), (7, 7500, 0, 0)'))
        self.assertEqual(walkin_gamers.find_walkin(self.db, 7, 'Bhanu'), 7500)
        self.assertEqual([r['id'] for r in search_booked_customers(self.db, 7, 'bhanu', 'name', 8)], [7642, 7641, 7639, 7500])


if __name__ == '__main__':
    unittest.main()
