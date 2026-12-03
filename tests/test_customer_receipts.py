import secrets
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from apps.workbench.bidmonitor_workbench.customer_receipts import CustomerAccess


class CustomerReceiptTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'private' / 'customer.db'
        self.access = CustomerAccess(self.path)
        self.alice = secrets.token_urlsafe(32)
        self.bob = secrets.token_urlsafe(32)

    def test_request_requires_confirmation_and_is_bound_to_browser_and_notice(self):
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(lambda _: self.access.request(self.alice, 'notice1'), range(12)))
        self.assertTrue(all(r == results[0] for r in results))
        application = results[0]
        self.assertFalse(application['granted'])
        self.assertFalse(self.access.authorized(self.alice, 'notice1'))
        self.assertFalse(self.access.authorized(application['reference'], 'notice1'))
        other = self.access.request(self.bob, 'notice1')
        self.assertNotEqual(other['reference'], application['reference'])
        reopened = CustomerAccess(self.path)
        for _ in range(2):
            self.assertTrue(reopened.confirm(application['reference'])['granted'])
        self.assertTrue(self.access.authorized(self.alice, 'notice1'))
        self.assertTrue(self.access.request(self.alice, 'notice1')['granted'])
        self.assertFalse(self.access.authorized(self.bob, 'notice1'))
        self.assertFalse(self.access.authorized(self.alice, 'notice2'))
        self.assertNotIn(self.alice.encode(), self.path.read_bytes())
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_pending_limit_and_unconfirmed_or_missing_requests(self):
        orders = [self.access.request(self.alice, f'p{i}') for i in range(32)]
        self.assertEqual(self.access.request(self.alice, 'p0'), orders[0])
        with self.assertRaises(ValueError):
            self.access.request(self.alice, 'p33')
        self.access.confirm(orders[0]['reference'])
        self.assertFalse(self.access.request(self.alice, 'p33')['granted'])
        with self.assertRaises(KeyError):
            self.access.confirm('BM-DOESNOTEXIST')
        with self.assertRaises(ValueError):
            self.access.request('too-short', 'p4')

    def test_cli_requires_explicit_confirmation_and_separate_database(self):
        order = self.access.request(self.bob, 'n2')
        command = [sys.executable, '-B', '-m', 'apps.workbench.bidmonitor_workbench.customer_receipts',
                   '--database', str(self.path), 'confirm', order['reference']]
        self.assertNotEqual(subprocess.run(command, capture_output=True).returncode, 0)
        self.assertFalse(self.access.authorized(self.bob, 'n2'))
        self.assertEqual(subprocess.run(command + ['--payment-verified'], capture_output=True).returncode, 0)
        self.assertTrue(self.access.authorized(self.bob, 'n2'))
        foreign = self.path.with_name('business.db')
        foreign.touch(mode=0o600)
        with sqlite3.connect(foreign) as db:
            db.execute('CREATE TABLE projects(id)')
        with self.assertRaises(ValueError):
            CustomerAccess(foreign)
        with sqlite3.connect(foreign) as db:
            self.assertEqual(db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall(), [('projects',)])

    def test_global_creation_cap_allows_existing_requests_and_expires(self):
        with patch('apps.workbench.bidmonitor_workbench.customer_receipts.time.time', return_value=1000):
            first = self.access.request(self.alice, 'n')
            self.access.confirm(first['reference'])
            for _ in range(99):
                self.access.request(secrets.token_urlsafe(32), 'n')
            with self.assertRaisesRegex(ValueError, '稍后再试'):
                self.access.request(self.bob, 'n')
            self.assertTrue(self.access.request(self.alice, 'n')['granted'])
            self.assertTrue(self.access.authorized(self.alice, 'n'))
        with patch('apps.workbench.bidmonitor_workbench.customer_receipts.time.time', return_value=1060):
            self.assertFalse(self.access.request(self.bob, 'n')['granted'])
