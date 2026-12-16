from unittest.mock import patch

from django.test import SimpleTestCase

from assets.forms import KEEP_SECRET_SENTINEL, QualificationManagementForm
from assets.models import QualificationManagement
from core.secret_store import MASKED_SECRET_PLACEHOLDER
from core.templatetags.editor import editor_sections


class QualificationEditorTests(SimpleTestCase):
    def test_edit_does_not_render_existing_password(self):
        obj = QualificationManagement(pk=1, password="fixture-secret")
        form = QualificationManagementForm(instance=obj)
        self.assertNotIn("fixture-secret", form.as_p())
        self.assertIn('type="password"', str(form["password"]))

    @patch("assets.forms.has_instance_secret", return_value=True)
    def test_blank_password_keeps_saved_secret(self, _has_secret):
        obj = QualificationManagement(pk=1, password=MASKED_SECRET_PLACEHOLDER)
        form = QualificationManagementForm({"password": "", "status": "启用"}, instance=obj)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data["password"], KEEP_SECRET_SENTINEL)
        self.assertEqual(form.save(commit=False).password, MASKED_SECRET_PLACEHOLDER)

    def test_all_fields_render_once(self):
        form = QualificationManagementForm()
        fields = [field.name for _, group in editor_sections(form) for field in group]
        self.assertCountEqual(fields, form.fields)
