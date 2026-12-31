# Copyright 2026 Nikolaus Weingartmair
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

import base64
import re
import time
from contextlib import contextmanager
from fractions import Fraction

import requests
from lxml import etree, html

from odoo import api, fields, models
from odoo.exceptions import UserError
from odoo.tools import config

from odoo.addons.l10n_at_ebinterface.models.account_edi_xml_ebinterface import (
    NO_VAT_NUMBER,
    schema_error,
)

from .account_edi_xml_ebinterface import SIMULATED_ORDER, SIMULATED_VAT
from .ebinterface_test_scenario import FOREIGN_IBAN

# Only the test system. It must not be possible to submit invoices by mistake.
TEST_HOST = "https://test.erechnung.gv.at"
TEST_URL = f"{TEST_HOST}/erb/de_AT/tec_test_upload"
TIMEOUT = 60
# robots.txt of the test system asks for ten seconds between two requests.
UPLOAD_DELAY = 10
UPLOAD_BATCH = 5

SIMULATED_IBAN = "AT611904300234573201"
SIMULATED_ADDRESS = {"street": "Fiktivgasse 10", "zip": "1010", "city": "Testort"}
# Values that stay when the XML is anonymized. All other texts are replaced.
KEPT_TAGS = {
    "AccountingCurrencyAmount",
    "Amount",
    "BaseAmount",
    "Country",
    "Date",
    "DocumentType",
    "DueDate",
    "InvoiceDate",
    "LineItemAmount",
    "PayableAmount",
    "PaymentDate",
    "Percentage",
    "PrepaidAmount",
    "Quantity",
    "RoundingAmount",
    "TaxAmount",
    "TaxPercent",
    "TaxableAmount",
    "TotalGrossAmount",
    "UnitPrice",
}
REPLACED_TAGS = {
    "BIC": "TESTATWW",
    "Email": "test@example.com",
    "IBAN": SIMULATED_IBAN,
    "InvoiceRecipientsBillerID": "12345678",
    "ZIP": "1010",
}


class _Rollback(Exception):
    pass


class EbinterfaceTestLine(models.Model):
    _name = "l10n_at.ebinterface.test.line"
    _description = "ebInterface Test Invoice"
    _order = "run_id desc, id"

    run_id = fields.Many2one(
        comodel_name="l10n_at.ebinterface.test.run",
        required=True,
        ondelete="cascade",
        index=True,
    )
    company_id = fields.Many2one(related="run_id.company_id", store=True)
    name = fields.Char(required=True)
    move_id = fields.Many2one(
        comodel_name="account.move", string="Invoice", ondelete="cascade"
    )
    state = fields.Selection(
        selection=[
            ("draft", "New"),
            ("export_error", "Not Exported"),
            ("ready", "Exported"),
            ("queued", "Waiting for Upload"),
            ("accepted", "Accepted"),
            ("rejected", "Rejected"),
            ("error", "Upload Failed"),
        ],
        default="draft",
        required=True,
        readonly=True,
    )
    expected = fields.Selection(
        selection=[("accepted", "Accepted"), ("rejected", "Rejected")],
        readonly=True,
        help="Result by the known rules of the test system",
    )
    unexpected = fields.Boolean(compute="_compute_unexpected", store=True)
    simulated = fields.Text(
        string="Filled or Missing Data",
        readonly=True,
        help="Data that is missing in Odoo. A real upload needs it.",
    )
    rule_errors = fields.Text(
        string="Broken Rules",
        readonly=True,
        help="Rules for public authorities the XML does not meet, checked in Odoo",
    )
    reimport_state = fields.Selection(
        selection=[("equal", "Equal"), ("different", "Different")],
        string="Import Check",
        readonly=True,
    )
    reimport_message = fields.Text(string="Import Differences", readonly=True)
    message = fields.Text(string="Result", readonly=True)
    xml_file = fields.Binary(string="XML", attachment=True, readonly=True)
    xml_filename = fields.Char(compute="_compute_xml_filename")

    @api.depends("state", "expected")
    def _compute_unexpected(self):
        for line in self:
            line.unexpected = (
                line.expected
                and line.state in ("accepted", "rejected", "export_error")
                and line.state != line.expected
            )

    def _compute_xml_filename(self):
        for line in self:
            line.xml_filename = f"ebinterface_test_{line.id}.xml"

    # Export

    @contextmanager
    def _rolled_back(self):
        """Undo all changes of records made in the block."""
        try:
            with self.env.cr.savepoint():
                yield
                raise _Rollback
        except _Rollback:
            self.env.invalidate_all()

    def _export(self):
        for line in self:
            line.write(line._get_export_values(line.move_id, line.run_id))

    @api.model
    def _get_export_values(self, move, run, number=None):
        """Return the values of a test line with the XML of the invoice."""
        simulated = []
        errors = []
        xml = None
        try:
            with self._rolled_back():
                move = move.with_company(run.company_id).with_context(
                    tracking_disable=True, l10n_at_ebi_simulate=run.simulate
                )
                if run.ignore_payments and not number:
                    move.sudo().line_ids.remove_move_reconcile()
                simulated = self._get_missing_data(move)
                if run.simulate:
                    self._fill_missing_data(move)
                builder = move.env["account.edi.xml.ebinterface"]
                xml, errors = builder._export_invoice(move)
        except UserError as error:
            errors = [str(error)]
        if xml and (run.anonymize or number):
            tree = etree.fromstring(xml)
            if run.anonymize:
                self._anonymize(
                    tree, number or f"TEST-{move.id}", generated=bool(number)
                )
            else:
                tree.find("{*}InvoiceNumber").text = number
            if error := schema_error(tree):
                errors, xml = [error], None
            else:
                xml = etree.tostring(tree, encoding="UTF-8", xml_declaration=True)
        rule_errors = self._check_federal_rules(etree.fromstring(xml)) if xml else []
        return {
            "state": "ready" if xml else "export_error",
            "expected": xml and ("rejected" if rule_errors else "accepted"),
            "rule_errors": "\n".join(rule_errors),
            "reimport_state": False,
            "reimport_message": False,
            "simulated": "\n".join(simulated),
            "message": "\n".join(errors),
            "xml_file": base64.b64encode(xml) if xml else False,
        }

    @api.model
    def _check_federal_rules(self, tree):
        """Return the broken rules of e-Rechnung.gv.at that are known.

        https://test.erechnung.gv.at/erb/de_AT/tec_formats_ebinterface
        """

        def number(node):
            return Fraction((node.text or "0").strip())

        def fits(value):
            return (value * 10000).denominator == 1

        errors = []
        lines = tree.findall("{*}Details/{*}ItemList/{*}ListLineItem")
        for index, line in enumerate(lines, start=1):
            price = line.find("{*}UnitPrice")
            base = Fraction(price.get("BaseQuantity", "1"))
            if not base or not (
                fits(number(price) / base)
                or fits(number(line.find("{*}Quantity")) / base)
            ):
                errors.append(
                    self.env._(
                        "Line %s: price and quantity have more than four decimals "
                        "after the division by the base quantity.",
                        index,
                    )
                )
        if len(lines) > 999:
            errors.append(self.env._("There are more than 999 lines."))
        order = (tree.findtext(".//{*}OrderReference/{*}OrderID") or "").strip()
        if not order:
            errors.append(self.env._("The order reference is missing."))
        elif re.fullmatch(r"\d{10}", order):
            errors.append(self.env._("The lines have no position of the order."))
        elif len(order.partition(":")[2] or order) > 50:
            errors.append(
                self.env._("The order reference has more than 50 characters.")
            )
        if not tree.findtext("{*}Biller/{*}InvoiceRecipientsBillerID"):
            errors.append(self.env._("The supplier number is missing."))
        payable = number(tree.find("{*}PayableAmount"))
        rounding = Fraction((tree.findtext("{*}RoundingAmount") or "0").strip())
        if abs(rounding) > Fraction(1, 100):
            errors.append(self.env._("The rounding amount is more than one cent."))
        if payable - rounding != number(tree.find("{*}TotalGrossAmount")):
            errors.append(
                self.env._("The payable amount differs from the total of the lines.")
            )
        if (
            payable
            and tree.get("DocumentType") != "CreditMemo"
            and tree.find("{*}PaymentMethod/{*}NoPayment") is not None
        ):
            errors.append(self.env._("The payment method is missing."))
        due_date = tree.findtext("{*}PaymentConditions/{*}DueDate")
        if due_date:
            days = fields.Date.to_date(due_date) - fields.Date.context_today(self)
            if days.days > 999:
                errors.append(self.env._("The due date is more than 999 days away."))
        return errors

    # Import

    def _check_reimport(self):
        """Import the XML as vendor bill, compare both and undo the import."""
        for line in self.filtered("xml_file"):
            xml = base64.b64decode(line.xml_file)
            try:
                with line._rolled_back():
                    differences = line._get_reimport_differences(xml)
            except UserError as error:
                differences = [str(error)]
            line.write(
                {
                    "reimport_state": "different" if differences else "equal",
                    "reimport_message": "\n".join(differences),
                }
            )

    def _get_reimport_differences(self, xml):
        tree = etree.fromstring(xml)
        env = self.with_company(self.company_id).with_context(tracking_disable=True).env
        journals = env["account.journal"]
        journal = journals.search(
            [
                *journals._check_company_domain(self.company_id),
                ("type", "=", "purchase"),
            ],
            limit=1,
        )
        if not journal:
            raise UserError(self.env._("The company has no purchase journal."))
        bill = env["account.move"].create(
            {"move_type": "in_invoice", "journal_id": journal.id}
        )
        bill._extend_with_attachments(
            env["ir.attachment"].create(
                {"name": "test.xml", "raw": xml, "mimetype": "application/xml"}
            )
        )
        currency = bill.currency_id
        lines = bill.invoice_line_ids.filtered(
            lambda line: line.display_type == "product"
        ).sorted("id")
        items = tree.findall("{*}Details/{*}ItemList/{*}ListLineItem")
        is_refund = tree.get("DocumentType") == "CreditMemo"
        checks = [
            (
                self.env._("Document type"),
                "in_refund" if is_refund else "in_invoice",
                bill.move_type,
            ),
            (self.env._("Currency"), tree.get("InvoiceCurrency"), currency.name),
        ]
        amounts = [
            (
                self.env._("Total"),
                float(tree.findtext("{*}TotalGrossAmount")),
                bill.amount_total,
            ),
            (
                self.env._("VAT"),
                sum(
                    float(node.text)
                    for node in tree.findall("{*}Tax/{*}TaxItem/{*}TaxAmount")
                ),
                bill.amount_tax,
            ),
        ]
        if len(lines) < len(items):
            checks.append((self.env._("Number of lines"), len(items), len(lines)))
        for index, (item, line) in enumerate(zip(items, lines, strict=False), start=1):
            amounts.append(
                (
                    self.env._("Line %s", index),
                    float(item.findtext("{*}LineItemAmount")),
                    line.price_subtotal,
                )
            )
        checks += [
            (label, f"{expected:.2f}", f"{amount:.2f}")
            for label, expected, amount in amounts
            if currency.compare_amounts(expected, amount)
        ]
        return [
            self.env._(
                "%(label)s: %(expected)s in the XML, %(amount)s after the import",
                label=label,
                expected=expected,
                amount=amount,
            )
            for label, expected, amount in checks
            if expected != amount
        ]

    # Preparation of the export

    @api.model
    def _get_missing_data(self, move):
        """Name the data a real upload needs and that is missing in Odoo."""
        move = move.with_context(l10n_at_ebi_simulate=False)
        builder = move.env["account.edi.xml.ebinterface"]
        supplier = move.company_id.partner_id
        customer = move.commercial_partner_id
        address = builder._get_ebinterface_customer_address(move)
        missing = []
        if not (builder._get_ebinterface_order_id(move) or "").strip():
            missing.append(self.env._("Order reference (customer reference)"))
        if not builder._get_ebinterface_supplier_number(supplier, customer, move):
            missing.append(self.env._("Supplier number at the customer"))
        if not builder._get_ebinterface_supplier_vat(move):
            missing.append(self.env._("VAT number of the company"))
        if not (supplier.email or "").strip():
            missing.append(self.env._("Email of the company"))
        for partner, label in (
            (supplier, self.env._("Address of the company")),
            (address, self.env._("Address of the customer")),
        ):
            if not all(partner[name] for name in (*SIMULATED_ADDRESS, "country_id")):
                missing.append(label)
        if self._needs_bank(move):
            missing.append(self.env._("Bank account with IBAN"))
        if not (customer.vat or "").strip(" /"):
            # The number is only required for some taxes and is never filled.
            missing.append(self.env._("VAT number of the customer (not filled)"))
        return missing

    @api.model
    def _needs_bank(self, move):
        builder = move.env["account.edi.xml.ebinterface"]
        number = (move.partner_bank_id.sanitized_acc_number or "").upper()
        return builder._ebinterface_uses_bank_transfer(move) and not re.fullmatch(
            r"[A-Z]{2}\d{2}[A-Z0-9]{11,30}", number
        )

    @api.model
    def _fill_missing_data(self, move):
        """Fill records. Only call it in ``_rolled_back``."""
        move = move.sudo()
        supplier = move.company_id.partner_id
        builder = move.env["account.edi.xml.ebinterface"]
        for partner in (supplier, builder._get_ebinterface_customer_address(move)):
            values = {
                name: value
                for name, value in SIMULATED_ADDRESS.items()
                if not (partner[name] or "").strip()
            }
            if not partner.country_id:
                values["country_id"] = self.env.ref("base.at").id
            if values:
                partner.write(values)
        if not (supplier.email or "").strip():
            supplier.email = REPLACED_TAGS["Email"]
        if self._needs_bank(move):
            banks = move.env["res.partner.bank"].with_context(active_test=False)
            move.partner_bank_id = banks.search(
                [
                    ("partner_id", "=", supplier.id),
                    ("sanitized_acc_number", "=", SIMULATED_IBAN),
                ],
                limit=1,
            ) or banks.create({"partner_id": supplier.id, "acc_number": SIMULATED_IBAN})

    @api.model
    def _anonymize(self, tree, number, generated=False):
        """Replace every text that is not known to be harmless.

        Generated invoices contain real data of the own company only. Their other
        texts stay, they are part of the test.
        """
        nodes = tree.iter(etree.Element)
        if generated:
            tree.find("{*}InvoiceNumber").text = number
            nodes = [
                node
                for path in ("{*}Biller", "{*}PaymentMethod")
                for part in tree.findall(path)
                for node in part.iter(etree.Element)
            ]
        for node in nodes:
            tag = etree.QName(node).localname
            text = (node.text or "").strip()
            if not text or tag in KEPT_TAGS:
                continue
            if tag == "InvoiceNumber":
                related = node.getparent() is not tree
                node.text = "TEST-0" if related else number
            elif tag == "VATIdentificationNumber":
                if text != NO_VAT_NUMBER:
                    node.text = SIMULATED_VAT
            elif generated and text == FOREIGN_IBAN:
                continue
            elif tag == "OrderID":
                # The rules differ for order numbers with ten digits.
                is_number = re.fullmatch(r"\d{10}", text)
                node.text = "4700000000" if is_number else SIMULATED_ORDER
            else:
                node.text = REPLACED_TAGS.get(tag, "Test")

    # Upload

    @api.model
    def _cron_upload(self):
        lines = self.search([("state", "=", "queued")], limit=UPLOAD_BATCH, order="id")
        testing = config["test_enable"]
        for index, line in enumerate(lines):
            if index and not testing:
                time.sleep(UPLOAD_DELAY)
            line._upload()
            if not testing:
                # The upload can't be undone: keep the result of every invoice.
                self.env.cr.commit()  # pylint: disable=invalid-commit
        if self.search_count([("state", "=", "queued")], limit=1):
            self.env.ref("l10n_at_ebinterface_test_upload.ir_cron_upload")._trigger()

    def _upload(self):
        self.ensure_one()
        try:
            state, message = self._send_to_test_system(base64.b64decode(self.xml_file))
        except (requests.RequestException, ValueError) as error:
            state, message = "error", str(error)
        self.write({"state": state, "message": message})

    @api.model
    def _send_to_test_system(self, xml):
        with requests.Session() as session:
            page = session.get(TEST_URL, timeout=TIMEOUT)
            page.raise_for_status()
            nonce = html.fromstring(page.content).xpath(
                "//form[.//input[@name='invoice']]//input[@name='$ph_nonce']/@value"
            )
            if not nonce:
                raise ValueError(self.env._("The upload form has changed."))
            answer = session.post(
                TEST_URL,
                data={"action": "perform", "$ph_nonce": nonce[0], "submitInvoice": ""},
                files={"invoice": ("invoice.xml", xml, "application/xml")},
                timeout=TIMEOUT,
            )
            answer.raise_for_status()
        return self._parse_answer(answer.content)

    @api.model
    def _parse_answer(self, content):
        """Return the state and the messages of the result page."""

        def text(node):
            return " ".join(node.text_content().split())

        parser = html.HTMLParser(encoding="utf-8")
        page = html.fromstring(content, parser=parser)
        alert = "//div[contains(concat(' ', @class, ' '), ' alert-%s ')]"
        if success := page.xpath(alert % "success"):
            return "accepted", text(success[0])
        errors = []
        for field in page.xpath(alert % "info" + "/ul/li"):
            label = (field.text or "").strip()
            details = [text(node) for node in field.xpath("./ul/li")]
            errors += [f"{label} {detail}".strip() for detail in details] or [
                text(field)
            ]
        if errors:
            return "rejected", "\n".join(errors)
        raise ValueError(self.env._("The answer of the test system is not understood."))
