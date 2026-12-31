# Copyright 2026 Nikolaus Weingartmair
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

import base64
from unittest.mock import MagicMock, patch

import requests
from lxml import etree

from odoo.exceptions import UserError
from odoo.tests import tagged

from odoo.addons.l10n_at_ebinterface.models.account_edi_xml_ebinterface import (
    schema_error,
)
from odoo.addons.l10n_at_ebinterface.tests.common import EbinterfaceCommon

from ..models.ebinterface_test_line import TEST_URL

ACCEPTED = """<html><body><div class="alert alert-success">Ihre e-Rechnung ist
technisch <strong>korrekt</strong>.</div>
<div class="my-3 alert alert-danger">Testfall</div></body></html>"""
REJECTED = """<html><body><div class="alert alert-danger">nicht korrekt</div>
<div class="alert alert-info"><div>Fehler:</div><ul><li>Feld "UnitPrice":<ul>
<li>[EBI61-0111]  Ungültig</li></ul></li></ul></div></body></html>"""
FORM = """<html><body><form><input name="q"/></form><form>
<input name="$ph_nonce" value="N+1="/><input name="invoice" type="file"/>
</form></body></html>"""


@tagged("post_install", "-at_install")
class TestEbinterfaceTestUpload(EbinterfaceCommon):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.run_model = cls.env["l10n_at.ebinterface.test.run"]
        cls.line_model = cls.env["l10n_at.ebinterface.test.line"]
        cls.test_run = cls.run_model.create({"random_count": 5})

    def _xml(self, line):
        tree = etree.fromstring(base64.b64decode(line.xml_file))
        self.assertFalse(schema_error(tree))
        return tree

    def test_load_and_anonymize(self):
        invoice = self._invoice()
        invoice.partner_id.street = "Geheimgasse 1"
        self.test_run.action_load_invoices()
        line = self.test_run.line_ids
        self.assertEqual((line.move_id, line.state), (invoice, "ready"))
        text = base64.b64decode(line.xml_file).decode()
        for secret in (
            "Fliederwerk",
            "Wolkenwerk",
            "Geheimgasse",
            "Testleistung",
            "TEST-KUNDE",
            "TEST-BESTELLUNG",
            "ATU23456784",
            "example.invalid",
            invoice.name,
        ):
            self.assertNotIn(secret, text)
        self.assertEqual(self._xml(line).findtext("{*}PayableAmount"), "120.00")
        with self.assertRaises(UserError):
            self.test_run.action_load_invoices()

    def test_real_data_is_kept_on_request(self):
        invoice = self._invoice()
        self.test_run.anonymize = False
        self.test_run.action_load_invoices()
        tree = self._xml(self.test_run.line_ids)
        self.assertEqual(tree.findtext("{*}InvoiceNumber"), invoice.name)
        self.assertEqual(
            tree.findtext("{*}InvoiceRecipient/{*}Address/{*}Name"),
            invoice.partner_id.name,
        )

    def test_missing_data_is_filled_in_the_xml_only(self):
        invoice = self._invoice()
        supplier = invoice.company_id.partner_id
        invoice.write({"ref": False, "partner_bank_id": False})
        supplier.write({"vat": False, "email": False, "street": False})
        self.customer.write({"zip": False, "country_id": False})
        self.test_run.action_load_invoices()
        line = self.test_run.line_ids
        self.assertEqual(line.state, "ready", line.message)
        self.assertEqual(len(line.simulated.splitlines()), 7)
        tree = self._xml(line)
        self.assertTrue(tree.findtext(".//{*}OrderReference/{*}OrderID"))
        self.assertTrue(tree.findtext(".//{*}InvoiceRecipientsBillerID"))
        self.assertFalse(invoice.ref or invoice.partner_bank_id)
        self.assertFalse(supplier.vat or supplier.email or supplier.street)
        self.assertFalse(self.customer.zip or self.customer.country_id)

        self.test_run.simulate = False
        self.test_run.action_export()
        self.assertEqual(line.state, "export_error")
        self.assertFalse(line.xml_file)

    def test_paid_invoice_is_exported_as_unpaid(self):
        invoice = self._invoice()
        self.env["account.payment.register"].with_context(
            active_model="account.move", active_ids=invoice.ids
        ).create({"amount": 20}).action_create_payments()
        self.assertEqual(invoice.amount_residual, 100)
        self.test_run.action_load_invoices()
        line = self.test_run.line_ids
        self.assertEqual(self._xml(line).findtext("{*}PayableAmount"), "120.00")
        self.assertEqual(invoice.amount_residual, 100)
        self.test_run.ignore_payments = False
        self.test_run.action_export()
        self.assertEqual(self._xml(line).findtext("{*}PayableAmount"), "100.00")

    def test_generate_leaves_no_records(self):
        models = ("account.move", "res.partner", "account.tax", "res.partner.bank")
        before = [self.env[model].search_count([]) for model in models]
        self.test_run.action_generate()
        lines = self.test_run.line_ids
        self.assertEqual(len(lines), 41)
        failed = lines.filtered(lambda line: line.state != "ready")
        self.assertEqual(failed.mapped("name"), ["Control character"])
        exported = lines - failed
        numbers = [self._xml(line).findtext("{*}InvoiceNumber") for line in exported]
        special = lines.filtered(lambda line: line.name == "Special characters")
        text = base64.b64decode(special.xml_file).decode()
        self.assertIn("Prüfung &lt;Ä&amp;Ö&gt;", text)
        self.assertNotIn("Fliederwerk", text)
        broken = lines.filtered("rule_errors").mapped("name")
        self.assertIn("One thousand lines", broken)
        self.assertNotIn("One line with 20% VAT", broken)
        self.assertEqual(len(set(numbers)), 40)
        after = [self.env[model].search_count([]) for model in models]
        self.assertEqual(before, after)

        files = lines.mapped("xml_file")
        self.test_run.action_generate()
        self.assertEqual(self.test_run.line_ids.mapped("xml_file"), files)

    def test_base_quantity_rule(self):
        self._invoice()
        self.test_run.action_load_invoices()
        tree = self._xml(self.test_run.line_ids)
        price = tree.find(".//{*}UnitPrice")
        for quantity, value, base, broken in (
            ("1", "10", "1.2", True),
            ("3", "25", "3", False),
            ("1", "10", "4", False),
            ("1", "10", "0", True),
        ):
            tree.find(".//{*}ListLineItem/{*}Quantity").text = quantity
            price.text = value
            price.set("BaseQuantity", base)
            self.assertEqual(bool(self.line_model._check_federal_rules(tree)), broken)

    def test_reimport(self):
        self._invoice([self._line(10.99, quantity=3, discount=5)])
        self.test_run.action_load_invoices()
        line = self.test_run.line_ids
        bills = self.env["account.move"].search_count([])
        self.test_run.action_reimport()
        self.assertEqual(line.reimport_state, "equal", line.reimport_message)
        self.assertEqual(self.env["account.move"].search_count([]), bills)

        tree = self._xml(line)
        tree.find("{*}TotalGrossAmount").text = "99.00"
        line.xml_file = base64.b64encode(etree.tostring(tree))
        self.test_run.action_reimport()
        self.assertEqual(line.reimport_state, "different")
        self.assertIn("Total: 99.00 in the XML", line.reimport_message)

    def test_upload(self):
        self._invoice()
        self.test_run.action_load_invoices()
        line = self.test_run.line_ids
        path = "odoo.addons.l10n_at_ebinterface_test_upload.models"
        path += ".ebinterface_test_line.requests.Session"
        with patch(path) as session_class:
            session = session_class.return_value.__enter__.return_value
            session.get.return_value = MagicMock(content=FORM.encode())
            for answer, state, message in (
                (ACCEPTED, "accepted", "technisch korrekt"),
                (REJECTED, "rejected", '"UnitPrice": [EBI61-0111] Ungültig'),
                ("<html><body>Wartung</body></html>", "error", "not understood"),
            ):
                line.state = "ready"
                session.post.return_value = MagicMock(content=answer.encode())
                self.test_run.action_upload()
                self.assertEqual(line.state, "queued")
                self.line_model._cron_upload()
                self.assertEqual(line.state, state)
                self.assertIn(message, line.message)
            self.assertEqual(session.post.call_args.args, (TEST_URL,))
            self.assertEqual(session.post.call_args.kwargs["data"]["$ph_nonce"], "N+1=")
            session.get.side_effect = requests.ConnectionError("offline")
            self.test_run.action_upload()
            self.line_model._cron_upload()
        self.assertEqual((line.state, line.message), ("error", "offline"))

    def test_stop_upload(self):
        self._invoice()
        self.test_run.action_load_invoices()
        self.test_run.action_upload()
        self.assertEqual(self.test_run.queued_count, 1)
        self.test_run.action_cancel_upload()
        self.assertEqual(self.test_run.line_ids.state, "ready")

    def test_unexpected_result(self):
        line = self.line_model.create(
            {"run_id": self.test_run.id, "name": "Test", "expected": "rejected"}
        )
        self.assertFalse(line.unexpected)
        line.state = "accepted"
        self.assertTrue(line.unexpected)
