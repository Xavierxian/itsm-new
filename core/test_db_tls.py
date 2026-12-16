import os
import ssl
from unittest.mock import Mock, patch

import pymysql
from django.test import SimpleTestCase

from bsecp import sqlserver_auth
from config.db_tls import mysql_tls_options


@patch.dict(os.environ, {"DJANGO_ENV": "production", "MYSQL_SSL_CA": "",
                         "MYSQL_AUTH_SSL_CA": "", "MONITORING_K8S_DB_SSL_CA": ""})
class DatabaseTransportTests(SimpleTestCase):
    def test_rejects_plain_server_before_sending_credentials(self):
        for prefix in ("MYSQL", "MYSQL_AUTH", "MONITORING_K8S_DB"):
            with self.subTest(prefix=prefix):
                db = pymysql.connect(user="test", password="dummy", defer_connect=True,
                                     **mysql_tls_options(prefix))
                self.assertTrue(db.ctx.check_hostname)
                self.assertEqual(db.ctx.verify_mode, ssl.CERT_REQUIRED)
                db.server_version = "8.0.30"
                db.server_capabilities = 0
                db._write_bytes = Mock()
                with self.assertRaisesRegex(pymysql.OperationalError, "SSL is required"):
                    db._request_authentication()
                db._write_bytes.assert_not_called()

    def test_monitoring_inherits_ca(self):
        with patch.dict(os.environ, {"MYSQL_SSL_CA": "/etc/itsm/ca.pem"}):
            self.assertEqual(mysql_tls_options("MONITORING_K8S_DB")["ssl"]["ca"], "/etc/itsm/ca.pem")

    def test_explicit_development_compatibility(self):
        with patch.dict(os.environ, {"DJANGO_ENV": "development"}):
            self.assertEqual(mysql_tls_options("MYSQL"), {})

    @patch("pyodbc.connect")
    def test_sqlserver_verified_connection_and_bound_parameters(self, connect):
        cfg = dict(HOST="db.example", USER="test", PASSWORD="a};b", NAME="test")
        cursor = connect.return_value.cursor.return_value.__enter__.return_value
        cursor.description = [("FId",)]
        cursor.fetchall.return_value = [(42,)]
        with self.settings(SQLSERVER_AUTH=cfg):
            rows = sqlserver_auth.fetch_authorization_record_rows("abc")
        dsn = connect.call_args.args[0]
        self.assertIn("Encrypt=yes;TrustServerCertificate=no;", dsn)
        self.assertIn("PWD={a}};b};", dsn)
        self.assertIn("LIKE ?", cursor.execute.call_args.args[0])
        self.assertEqual(rows[0].FId, 42)
