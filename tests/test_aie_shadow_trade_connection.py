import os
import unittest
from unittest.mock import patch

import certifi

import browser_dashboard.main as dashboard
from aie_shadow_trade_api import AIEShadowTradeConnectionError


class _Result:
    def __init__(self, row):
        self.row = row

    def fetchone(self):
        return self.row


class _Connection:
    def __init__(self, identity=None):
        self.identity = identity or {
            "db": "amt_research",
            "usr": "aie_shadow_trade_login",
            "su": "aie_shadow_trade_login",
        }
        self.closed = False

    def execute(self, sql):
        if "current_database()" in sql:
            return _Result(self.identity)
        if "transaction_read_only" in sql:
            return _Result({"transaction_read_only": "off"})
        raise AssertionError("Unexpected SQL in connection unit test")

    def close(self):
        self.closed = True


class AIEShadowTradeConnectionTests(unittest.TestCase):
    def setUp(self):
        self.dsn = (
            f"postgresql://aie_shadow_trade_login:unit-test-only@"
            f"{dashboard.EXPECTED_AIE_HOST}/amt_research"
            "?sslmode=verify-ca&sslrootcert=/invalid/old-root.crt&channel_binding=require"
        )

    def test_conn01_uses_verified_tls_certifi_bundle_and_ipv4_hostaddr(self):
        connection = _Connection()
        with patch.dict(os.environ, {"AIE_SHADOW_TRADE_DATABASE_URL": self.dsn}), \
             patch.object(dashboard.socket, "getaddrinfo", return_value=[
                 (2, 1, 6, "", ("203.0.113.10", 5432))
             ]) as dns, \
             patch.object(dashboard.psycopg, "connect", return_value=connection) as connect:
            result = dashboard._connect_aie_shadow_trade_writer()

        self.assertIs(result, connection)
        dns.assert_called_once()
        kwargs = connect.call_args.kwargs
        self.assertEqual(kwargs["hostaddr"], "203.0.113.10")
        self.assertEqual(kwargs["sslmode"], "verify-full")
        self.assertEqual(kwargs["sslrootcert"], certifi.where())
        self.assertEqual(kwargs["row_factory"], dashboard.dict_row)
        # channel_binding remains an ordinary libpq URL option; caller-supplied
        # SSL mode/root-cert overrides cannot weaken the explicit TLS settings.

    def test_conn02_invalid_url_is_classified_without_dns_or_connect(self):
        with patch.dict(os.environ, {"AIE_SHADOW_TRADE_DATABASE_URL": "not-a-dsn"}), \
             patch.object(dashboard.socket, "getaddrinfo") as dns, \
             patch.object(dashboard.psycopg, "connect") as connect:
            with self.assertRaises(AIEShadowTradeConnectionError) as caught:
                dashboard._connect_aie_shadow_trade_writer()
        self.assertEqual(caught.exception.stage, "URL_VALIDATION")
        dns.assert_not_called()
        connect.assert_not_called()

    def test_conn03_dns_failure_has_its_own_stage(self):
        with patch.dict(os.environ, {"AIE_SHADOW_TRADE_DATABASE_URL": self.dsn}), \
             patch.object(dashboard.socket, "getaddrinfo", side_effect=OSError("dns unavailable")):
            with self.assertRaises(AIEShadowTradeConnectionError) as caught:
                dashboard._connect_aie_shadow_trade_writer()
        self.assertEqual(caught.exception.stage, "DNS_IPV4")
        self.assertEqual(caught.exception.exception_class, "OSError")

    def test_conn04_tls_or_auth_failure_has_its_own_stage(self):
        with patch.dict(os.environ, {"AIE_SHADOW_TRADE_DATABASE_URL": self.dsn}), \
             patch.object(dashboard.socket, "getaddrinfo", return_value=[
                 (2, 1, 6, "", ("203.0.113.10", 5432))
             ]), \
             patch.object(dashboard.psycopg, "connect", side_effect=OSError("private failure text")):
            with self.assertRaises(AIEShadowTradeConnectionError) as caught:
                dashboard._connect_aie_shadow_trade_writer()
        self.assertEqual(caught.exception.stage, "TLS_OR_AUTH")
        self.assertEqual(caught.exception.exception_class, "OSError")
        self.assertNotIn("private failure text", str(caught.exception))

    def test_conn05_identity_mismatch_closes_connection_and_is_classified(self):
        connection = _Connection(identity={
            "db": "wrong_db", "usr": "aie_shadow_trade_login",
            "su": "aie_shadow_trade_login",
        })
        with patch.dict(os.environ, {"AIE_SHADOW_TRADE_DATABASE_URL": self.dsn}), \
             patch.object(dashboard.socket, "getaddrinfo", return_value=[
                 (2, 1, 6, "", ("203.0.113.10", 5432))
             ]), \
             patch.object(dashboard.psycopg, "connect", return_value=connection):
            with self.assertRaises(AIEShadowTradeConnectionError) as caught:
                dashboard._connect_aie_shadow_trade_writer()
        self.assertEqual(caught.exception.stage, "IDENTITY_CHECK")
        self.assertTrue(connection.closed)


if __name__ == "__main__":
    unittest.main(verbosity=2)
