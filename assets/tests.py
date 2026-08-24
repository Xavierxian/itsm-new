from datetime import datetime, timedelta
from unittest.mock import patch

from django.test import SimpleTestCase

from assets.domain_scanner import CN_TZ, ScanResult, build_csv, build_risk, build_summary, scan_result_from_dict
from assets.forms import VirtualMachineForm
from assets.models import VirtualMachine
from core.secret_store import MASKED_SECRET_PLACEHOLDER


class VirtualMachineSecretFormTests(SimpleTestCase):
    def test_new_password_is_saved_in_assets_field(self):
        form = VirtualMachineForm(data={"boot_password": "new-secret"}, instance=VirtualMachine())

        self.assertTrue(form.is_valid(), form.errors)
        instance = form.save(commit=False)

        self.assertEqual(instance.boot_password, "new-secret")

    def test_edit_without_password_migrates_existing_encrypted_secret_to_assets_field(self):
        instance = VirtualMachine(id=7, boot_password=MASKED_SECRET_PLACEHOLDER)

        with (
            patch("assets.forms.has_instance_secret", return_value=True),
            patch("assets.forms.get_instance_secret", return_value="old-secret"),
        ):
            form = VirtualMachineForm(data={"boot_password": ""}, instance=instance)

            self.assertTrue(form.is_valid(), form.errors)
            updated = form.save(commit=False)

        self.assertEqual(form.cleaned_data["boot_password"], "old-secret")
        self.assertEqual(updated.boot_password, "old-secret")

    def test_saving_plaintext_password_removes_legacy_encrypted_copy(self):
        form = VirtualMachineForm(data={"boot_password": "new-secret"}, instance=VirtualMachine())

        self.assertTrue(form.is_valid(), form.errors)
        with (
            patch.object(form.instance, "save"),
            patch("assets.forms.set_instance_secret") as delete_secret,
        ):
            form.save(commit=True)

        delete_secret.assert_called_once()
        self.assertEqual(delete_secret.call_args.args[1:], ("boot_password", ""))


class DomainScanRiskTests(SimpleTestCase):
    def cert_date(self, days_from_now):
        return (datetime.now(CN_TZ) + timedelta(days=days_from_now)).strftime("%Y-%m-%d %H:%M:%S")

    def test_ok_when_443_is_reachable_and_certificate_period_is_available(self):
        result = build_risk(
            ScanResult(
                domain="example.com",
                dns_ok=True,
                tcp_443_ok=True,
                tcp_80_ok=False,
                http_ok=False,
                ssl_ok=True,
                ssl_issue_date="2026-01-01 00:00:00",
                ssl_expire_date="2026-12-31 23:59:59",
                ssl_days_left=120,
            )
        )

        self.assertEqual(result.risk_level, "OK")

    def test_ok_when_80_is_reachable_and_certificate_period_is_available(self):
        result = build_risk(
            ScanResult(
                domain="example.com",
                dns_ok=True,
                tcp_443_ok=False,
                tcp_80_ok=True,
                http_ok=False,
                ssl_ok=True,
                ssl_issue_date="2026-01-01 00:00:00",
                ssl_expire_date="2026-12-31 23:59:59",
                ssl_days_left=120,
            )
        )

        self.assertEqual(result.risk_level, "OK")

    def test_error_when_both_ports_are_unreachable(self):
        result = build_risk(
            ScanResult(
                domain="example.com",
                dns_ok=True,
                tcp_443_ok=False,
                tcp_80_ok=False,
                http_ok=False,
                ssl_ok=True,
                ssl_issue_date="2026-01-01 00:00:00",
                ssl_expire_date="2026-12-31 23:59:59",
                ssl_days_left=120,
            )
        )

        self.assertEqual(result.risk_level, "ERROR")
        self.assertIn("TCP 443和80端口均连接失败", result.risk_reason)

    def test_error_when_certificate_period_is_unavailable(self):
        result = build_risk(
            ScanResult(
                domain="example.com",
                dns_ok=True,
                tcp_443_ok=True,
                tcp_80_ok=False,
                http_ok=False,
                ssl_ok=False,
                ssl_days_left=-1,
            )
        )

        self.assertEqual(result.risk_level, "ERROR")
        self.assertIn("证书周期未获取", result.risk_reason)

    def test_http_success_does_not_replace_443_or_80_port_success(self):
        result = build_risk(
            ScanResult(
                domain="example.com",
                dns_ok=True,
                tcp_443_ok=False,
                tcp_80_ok=False,
                http_ok=True,
                ssl_ok=True,
                ssl_issue_date="2026-01-01 00:00:00",
                ssl_expire_date="2026-12-31 23:59:59",
                ssl_days_left=120,
            )
        )

        self.assertEqual(result.risk_level, "ERROR")

    def test_saved_result_is_recalculated_with_current_risk_rules(self):
        result = scan_result_from_dict(
            {
                "domain": "example.com",
                "dns_ok": True,
                "tcp_443_ok": True,
                "tcp_80_ok": False,
                "http_ok": False,
                "ssl_ok": True,
                "ssl_issue_date": "2026-01-01 00:00:00",
                "ssl_expire_date": "2026-12-31 23:59:59",
                "ssl_days_left": 120,
                "risk_level": "ERROR",
                "risk_reason": "HTTP访问异常",
            }
        )

        self.assertEqual(result.risk_level, "OK")
        self.assertEqual(result.risk_reason, "正常")

    def test_expired_certificate_is_warning_with_expired_label(self):
        result = build_risk(
            ScanResult(
                domain="example.com",
                dns_ok=True,
                tcp_443_ok=True,
                ssl_ok=True,
                ssl_issue_date=self.cert_date(-120),
                ssl_expire_date=self.cert_date(-3),
                ssl_days_left=120,
            )
        )

        self.assertEqual(result.risk_level, "WARN")
        self.assertEqual(result.risk_label, "已过期")
        self.assertEqual(result.ssl_days_tone, "danger")

    def test_certificate_expiring_within_30_days_is_warning(self):
        result = build_risk(
            ScanResult(
                domain="example.com",
                dns_ok=True,
                tcp_443_ok=True,
                ssl_ok=True,
                ssl_issue_date=self.cert_date(-120),
                ssl_expire_date=self.cert_date(10),
                ssl_days_left=120,
            )
        )

        self.assertEqual(result.risk_level, "WARN")
        self.assertEqual(result.risk_label, "即将到期")

    def test_summary_counts_expired_and_expiring_certificates_as_warning(self):
        expired = build_risk(
            ScanResult(
                domain="expired.example.com",
                dns_ok=True,
                tcp_443_ok=True,
                ssl_ok=True,
                ssl_issue_date=self.cert_date(-120),
                ssl_expire_date=self.cert_date(-3),
                ssl_days_left=120,
            )
        )
        expiring = build_risk(
            ScanResult(
                domain="expiring.example.com",
                dns_ok=True,
                tcp_443_ok=True,
                ssl_ok=True,
                ssl_issue_date=self.cert_date(-120),
                ssl_expire_date=self.cert_date(10),
                ssl_days_left=120,
            )
        )

        summary = build_summary([expired, expiring])

        self.assertEqual(summary["warn"], 2)

    def test_summary_counts_dns_failures_for_dns_error_card(self):
        summary = build_summary(
            [
                build_risk(
                    ScanResult(
                        domain="bad.example.com",
                        dns_ok=False,
                        tcp_443_ok=False,
                        tcp_80_ok=False,
                        ssl_ok=False,
                    )
                )
            ]
        )

        self.assertEqual(summary["dns_error"], 1)
        self.assertEqual(summary["ssl_warning"], 1)

    def test_csv_exports_visible_report_columns(self):
        result = build_risk(
            ScanResult(
                domain="www.example.com",
                dns_ok=True,
                ip_list="192.0.2.1",
                tcp_443_ok=True,
                tcp_80_ok=True,
                service_type="网站",
                ssl_ok=True,
                ssl_issue_date=self.cert_date(-30),
                ssl_expire_date=self.cert_date(120),
                ssl_days_left=120,
            )
        )

        csv_text = build_csv([result])
        header = csv_text.splitlines()[0]

        self.assertEqual(header, "域名,解析IP,TCP 443,TCP 80,服务类型,证书颁发日期,证书截止日期,剩余天数,风险等级,详情")
        self.assertIn("www.example.com", csv_text)
        self.assertIn("正常", csv_text)
