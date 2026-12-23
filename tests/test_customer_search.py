import unittest
from sqlalchemy import create_engine, text
from services import cafe_gamers
from services.customer_search import search_booked_customers


class CustomerSearchTests(unittest.TestCase):
    def setUp(self):
        cafe_gamers._ready = False  # each test has its own database
        self.engine = create_engine('sqlite://')
        self.addCleanup(self.engine.dispose)
        self.db = self.engine.connect()
        self.addCleanup(self.db.close)
        for sql in (
            'CREATE TABLE users (id INTEGER, name TEXT)',
            'CREATE TABLE contact_info (parent_id INTEGER, parent_type TEXT, phone TEXT, email TEXT)',
            'CREATE TABLE transactions (id INTEGER, vendor_id INTEGER, user_id INTEGER)',
            'CREATE TABLE monthly_credit_accounts (id INTEGER, vendor_id INTEGER, user_id INTEGER, '
            'customer_name TEXT, phone_number TEXT, whatsapp_number TEXT, email TEXT)',
            "INSERT INTO users VALUES (1, 'Old Customer'), (2, 'Recent Customer'), (3, 'Other Cafe'), (4, 'Old_Customer')",
            "INSERT INTO contact_info VALUES (1, 'user', '8989785456', 'old@example.com'), (2, 'user', '1234567890', NULL)",
            'INSERT INTO transactions VALUES (1, 7, 1), (2, 8, 3), (3, 7, 4)',
        ):
            self.db.execute(text(sql))
        self.db.execute(text('INSERT INTO transactions VALUES (:id, 7, 2)'), [{'id': i} for i in range(10, 1010)])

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
        self.db.execute(text('INSERT INTO transactions VALUES (6000, 7, 6000)'))
        for field, query in [('name', 'sharma'), ('all', 'Sharma'), ('phone', '98111'), ('all', '98111'), ('phone', '+9198111')]:
            self.assertEqual([r['id'] for r in search_booked_customers(self.db, 7, query, field, 8)], [6000], (field, query))
        self.assertEqual(search_booked_customers(self.db, 7, 'harma', 'name', 8), [])


if __name__ == '__main__':
    unittest.main()
