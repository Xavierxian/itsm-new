from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlparse

from django.test import RequestFactory, SimpleTestCase
from django.utils import timezone

from assets.views import QualificationManagementListView
from core.views import SearchableListView


class QualificationManagementListViewTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def test_expiry_cards_clear_existing_status_filter(self):
        view = QualificationManagementListView()
        view.request = self.factory.get(
            "/assets/qualifications/",
            {"status": "停用", "q": "资质"},
        )
        base_queryset = MagicMock()
        base_queryset.count.return_value = 2
        base_queryset.filter.return_value.count.return_value = 1
        base_queryset.values.return_value.annotate.return_value.order_by.return_value = []

        with (
            patch.object(SearchableListView, "get_context_data", return_value={}),
            patch.object(view, "_base_queryset", return_value=base_queryset),
        ):
            context = view.get_context_data()

        for label, scope in (("30天内到期", "soon"), ("已过期", "expired")):
            card = next(card for card in context["summary_cards"] if card["label"] == label)
            query = parse_qs(urlparse(card["filter_url"]).query)

            self.assertEqual(query.get("expiry_scope"), [scope])
            self.assertEqual(query.get("q"), ["资质"])
            self.assertNotIn("status", query)

    def test_expired_date_cell_is_marked_for_danger_styling(self):
        today = timezone.localdate()
        objects = [
            self._qualification(expire_date=today - timedelta(days=1)),
            self._qualification(expire_date=today),
            self._qualification(expire_date=today + timedelta(days=1)),
        ]

        rows = QualificationManagementListView().get_rows(objects)
        expiry_cells = [
            next(cell for cell in row["cells"] if cell["accessor"] == "expire_date")
            for row in rows
        ]

        self.assertTrue(expiry_cells[0]["is_expired"])
        self.assertFalse(expiry_cells[1]["is_expired"])
        self.assertFalse(expiry_cells[2]["is_expired"])

    def test_days_left_matches_expiry_filter_boundaries(self):
        today = timezone.localdate()
        objects = [
            self._qualification(today + timedelta(days=days) if days is not None else None)
            for days in (-1, 0, 30, 31, None)
        ]
        rows = QualificationManagementListView().get_rows(objects)
        self.assertEqual(
            [row["fields"]["expire_date"]["days_left"] for row in rows],
            [None, 0, 30, None, None],
        )

    def _qualification(self, expire_date):
        return SimpleNamespace(
            pk=1,
            qualification_category="微信小程序",
            qualification_name="测试资质",
            belong_entity="测试主体",
            belong_department="测试部门",
            manager="管理员",
            status_label="启用",
            expire_date=expire_date,
            cost="300",
            supplier_name="微信",
            purchase_detail_count=0,
            last_update_time=None,
        )
