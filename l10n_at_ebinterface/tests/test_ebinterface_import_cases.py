# Copyright 2026 ffriedolin
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

import re
from copy import deepcopy

import polib
from lxml import etree

from odoo.tests import tagged
from odoo.tools import file_path

from .. import uninstall_hook
from ..models.res_partner import EBINTERFACE_FORMAT
from .common import INVOICE_DATE, MODULE, EbinterfaceCommon, set_tax, set_totals


@tagged("post_install", "-at_install")
class TestEbinterfaceImportCases(EbinterfaceCommon):
    """VAT by rate and category, rounding tolerance, numbers, currencies, export."""

    def _set_receiver_chf_rate(self):
        chf = self.setup_other_currency("CHF")
        self.env["res.currency.rate"].create(
            {
                "name": INVOICE_DATE,
                "currency_id": chf.id,
                "company_id": self.receiver.id,
                "rate": 2.0,
            }
        )

    def test_offsetting_vat_amounts_block_autopost(self):
        tree = self._tree()
        item = tree.find(".//{*}ListLineItem")
        other = deepcopy(item)
        item.addnext(other)
        set_tax(other.find("{*}TaxItem"), "60.00", "10", "AA", "6.00")
        high = tree.find("{*}Tax/{*}TaxItem")
        low = deepcopy(other.find("{*}TaxItem"))
        high.addnext(low)
        set_totals(tree, "138.00")
        self._autopost()
        self.assertEqual(self._bill(tree).state, "posted")

        tree.find("{*}InvoiceNumber").text = "TEST-GRUPPENBETRAEGE"
        high.find("{*}TaxAmount").text = "11.50"
        low.find("{*}TaxAmount").text = "6.50"
        bill = self._bill(tree)
        self.assertEqual((bill.amount_untaxed, bill.amount_tax), (120, 18))
        self.assertEqual(bill.state, "draft")

        # A missing rate is reported once.
        tree.find("{*}InvoiceNumber").text = "TEST-SATZ-FEHLT"
        high.find("{*}TaxAmount").text = "12.00"
        low.getparent().remove(low)
        notes = " ".join(self._bill(tree).message_ids.mapped("body"))
        self.assertIn("The VAT breakdown differs from the invoice lines", notes)
        self.assertNotIn("The VAT of 10", notes)

    def test_zero_rate_category_mismatch_requires_review(self):
        tree = self._tree()
        for tax in tree.findall(".//{*}TaxItem"):
            set_tax(tax, "60.00", "0", "O", "0.00")
        set_totals(tree, "60.00")
        self._autopost()
        self.assertEqual(self._bill(tree).state, "posted")
        tree.find("{*}InvoiceNumber").text = "TEST-NULLGRUPPE"
        percent = tree.find("{*}Tax/{*}TaxItem/{*}TaxPercent")
        percent.set("TaxCategoryCode", "AE")
        bill = self._bill(tree)
        self.assertEqual(bill.amount_total, 60)
        self.assertEqual(bill.state, "draft")

    def test_zero_rate_purchase_tax_requires_unique_candidate(self):
        taxes = self.env["account.tax"].with_company(self.receiver)
        taxes.search(
            [
                *taxes._check_company_domain(self.receiver),
                ("country_id", "=", self.receiver.account_fiscal_country_id.id),
                ("type_tax_use", "=", "purchase"),
                ("amount_type", "=", "percent"),
                ("amount", "=", 0),
            ]
        ).active = False
        template = self.chart.with_company(self.receiver).ref(
            "account_tax_template_purchase_eu_0_code071"
        )
        first = template.copy({"name": "Teststeuer Null A", "active": True})
        second = template.copy({"name": "Teststeuer Null B", "active": False})
        self._autopost()
        for category in ("E", "G"):
            with self.subTest(category=category):
                tree = self._tree()
                for tax in tree.findall(".//{*}TaxItem"):
                    set_tax(tax, "60.00", "0", category, "0.00")
                set_totals(tree, "60.00")
                ref = tree.find("{*}InvoiceNumber")

                second.active = False
                ref.text = f"TEST-NULL-EINDEUTIG-{category}"
                bill = self._bill(tree)
                self.assertEqual(bill.invoice_line_ids.tax_ids, first)
                self.assertEqual(bill.amount_total, 60)
                self.assertEqual(bill.state, "posted")

                second.active = True
                ref.text = f"TEST-NULL-MEHRDEUTIG-{category}"
                bill = self._bill(tree)
                self.assertFalse(bill.invoice_line_ids.tax_ids)
                self.assertEqual(bill.amount_total, 60)
                self.assertEqual(bill.state, "draft")
                notes = " ".join(bill.message_ids.mapped("body"))
                self.assertIn("Multiple 0% purchase taxes", notes)
                self.assertIn(first.name, notes)
                self.assertIn(second.name, notes)

    def test_global_rounding_uses_booked_base(self):
        self.receiver.tax_calculation_rounding_method = "round_globally"
        tree = self._tree()
        item = tree.find(".//{*}ListLineItem")
        item.remove(item.find("{*}ReductionAndSurchargeListLineItemDetails"))
        item.find("{*}Quantity").text = "12.12"
        price = item.find("{*}UnitPrice")
        price.attrib.pop("BaseQuantity")
        price.text = "12.12"
        item.find("{*}LineItemAmount").text = "146.89"
        set_tax(item.find("{*}TaxItem"), "146.89", "20", "S", "29.38")
        item.addnext(deepcopy(item))
        set_tax(tree.find("{*}Tax/{*}TaxItem"), "293.78", "20", "S", "58.76")
        set_totals(tree, "352.54")
        bill = self._bill(tree)
        self.assertEqual((bill.amount_untaxed, bill.amount_total), (293.78, 352.54))

    def test_included_tax_base_cent(self):
        self.env["account.tax"].with_company(self.receiver).search(
            [
                ("company_id", "=", self.receiver.id),
                ("type_tax_use", "=", "purchase"),
                ("amount", "=", 20),
            ]
        ).price_include_override = "tax_included"
        tree = self._tree()
        tree.find("{*}Tax/{*}TaxItem/{*}TaxableAmount").text = "60.01"
        set_totals(tree, "72.01")
        bill = self._bill(tree)
        self.assertTrue(bill.invoice_line_ids.tax_ids.price_include)
        self.assertEqual((bill.amount_untaxed, bill.amount_tax), (60.01, 12.0))

    def test_reverse_charge_lines_survive_ordinary_vat_correction(self):
        rc = self.chart.with_company(self.receiver).ref(
            "account_tax_template_purchase_rev_charge_1a"
        )
        self.assertTrue(rc.has_negative_factor)
        self._map_purchase_tax(rc)
        tree = self._tree()
        item = tree.find(".//{*}ListLineItem")
        reverse = deepcopy(item)
        item.addnext(reverse)
        set_tax(reverse.find("{*}TaxItem"), "60.00", "0", "AE", "0.00")
        group = tree.find("{*}Tax/{*}TaxItem")
        group.addnext(deepcopy(reverse.find("{*}TaxItem")))
        group.find("{*}TaxAmount").text = "12.01"
        set_totals(tree, "132.01")
        bill = self._bill(tree)
        rc_lines = bill.line_ids.filtered(lambda line: line.tax_line_id == rc)
        self.assertEqual(sorted(rc_lines.mapped("amount_currency")), [-12.0, 12.0])
        self.assertEqual((bill.amount_tax, bill.amount_total), (12.01, 132.01))

    def test_rounding_line_does_not_increase_tax_tolerance(self):
        tree = self._tree()
        set_tax(tree.find("{*}Tax/{*}TaxItem"), "60.01", "20", "S", "12.02")
        set_totals(tree, "72.03")
        self._autopost()
        bill = self._bill(tree)
        self.assertEqual(bill.amount_untaxed, 60.01)
        self.assertEqual(bill.amount_tax, 12.00)
        self.assertEqual(bill.state, "draft")

    def test_one_yen_exceeds_single_xml_line_cent_tolerance(self):
        self.setup_other_currency("JPY", rounding=1)
        tree = self._tree()
        tree.set("InvoiceCurrency", "JPY")
        tree.find("{*}Tax/{*}TaxItem/{*}TaxableAmount").text = "61"
        set_totals(tree, "73")
        bill = self._bill(tree)
        self.assertEqual(bill.currency_id.name, "JPY")
        self.assertEqual(bill.amount_untaxed, 60)
        self.assertEqual(len(bill.invoice_line_ids), 1)

    def test_negative_foreign_invoice_rounding_without_supplier(self):
        self._set_receiver_chf_rate()
        tree = self._tree()
        tree.set("InvoiceCurrency", "CHF")
        tree.find("{*}Biller/{*}VATIdentificationNumber").text = "ATU00000000"
        item = tree.find(".//{*}ListLineItem")
        item.remove(item.find("{*}ReductionAndSurchargeListLineItemDetails"))
        item.find("{*}Quantity").text = "-2"
        item.find("{*}LineItemAmount").text = "-80.00"
        set_tax(item.find("{*}TaxItem"), "-80.00", "20", "S", "-16.00")
        set_tax(tree.find("{*}Tax/{*}TaxItem"), "-80.01", "20", "S", "-16.01")
        set_totals(tree, "-96.02")
        bill = self._bill(tree)
        self.assertFalse(bill.partner_id)
        self.assertEqual((bill.move_type, bill.state), ("in_refund", "draft"))
        self.assertEqual(bill.currency_id.name, "CHF")
        self.assertEqual((bill.amount_tax, bill.amount_residual), (16.01, 96.02))
        tax = bill.line_ids.filtered("tax_line_id")
        self.assertEqual(tax.amount_currency, -16.01)
        self.assertEqual(tax.currency_rate, 2.0)
        self.assertEqual(tax.balance, -8.01)

    def test_canonical_vat_only_match(self):
        tree = self._tree()
        tree.find("{*}Biller/{*}VATIdentificationNumber").text = "ATU-12345675"
        bill = self._bill(tree)
        self.assertEqual(bill.partner_id, self.vendor)

    def test_different_eur_vat_on_chf_bill_requires_review(self):
        self._set_receiver_chf_rate()
        tree = self._tree()
        tree.set("InvoiceCurrency", "CHF")
        self._autopost()
        control = self._bill(tree)
        self.assertEqual(control.company_currency_id.name, "EUR")
        self.assertEqual(abs(control.amount_tax_signed), 6.0)
        self.assertEqual(control.state, "posted")
        tree.find("{*}InvoiceNumber").text = "TEST-FREMDWAEHRUNG"
        tax_item = tree.find("{*}Tax/{*}TaxItem")
        amount = etree.SubElement(
            tax_item,
            etree.QName(etree.QName(tree).namespace, "AccountingCurrencyAmount"),
            Currency="EUR",
        )
        amount.text = "6.28"
        bill = self._bill(tree)
        self.assertEqual(bill.amount_tax, 12)
        self.assertTrue(abs(bill.amount_tax_signed) == 6.28 or bill.state == "draft")

    def test_blank_invoice_number_requires_review(self):
        self._autopost()
        tree = self._tree()
        self.assertEqual(self._bill(tree).state, "posted")
        tree.find("{*}InvoiceNumber").text = " "
        bill = self._bill(tree)
        self.assertFalse(bill.ref)
        self.assertEqual(bill.partner_id, self.vendor)
        self.assertEqual(bill.state, "draft")

    def test_format_change_omits_old_mail_attachment(self):
        invoice = self._invoice()
        self.sender._generate_and_send_invoices(invoice, sending_methods={"manual"})
        attachment = invoice.l10n_at_ebi_xml_id
        self.assertTrue(attachment)
        settings = self.sender._get_default_sending_settings(
            invoice, sending_methods={"email"}, invoice_edi_format=False
        )
        files = self.sender._get_mail_params(invoice, settings)["attachments"]
        self.assertNotIn((attachment.name, attachment.raw), files)

    def test_empty_tax_group_requires_biller_vat(self):
        empty_group = self.group_of_taxes(self.env["account.tax"], type_tax_use="sale")
        invoice = self._invoice([self._line(100, empty_group)])
        invoice.company_id.partner_id.vat = False
        self.assertFalse(empty_group.flatten_taxes_hierarchy())
        self.assertIn(
            "Enter the invoicing company's VAT number.",
            self.builder._check_ebinterface_export(invoice),
        )

    def test_uninstall_clears_format_in_both_companies(self):
        partners = [
            self.customer.with_company(company)
            for company in (self.env.company, self.receiver)
        ]
        for partner in partners:
            partner.invoice_edi_format_store = EBINTERFACE_FORMAT
        self.env.flush_all()
        self.env.invalidate_all()
        self.assertEqual(
            [partner.invoice_edi_format_store for partner in partners],
            [EBINTERFACE_FORMAT, EBINTERFACE_FORMAT],
        )
        uninstall_hook(self.env)
        self.env.invalidate_all()
        for partner in partners:
            self.assertFalse(partner.invoice_edi_format_store)

    def test_foreign_vat_requires_review(self):
        self._autopost()
        for vat, country, rate, amount, category, reported in (
            ("DE123456788", "DE", "19", "11.40", "S", True),
            ("ATU00000000", "FR", "20", "12.00", "S", True),
            ("ATU12345675", "DE", "20", "12.00", "S", False),
            ("DE123456788", "DE", "0", "0.00", "O", False),
        ):
            with self.subTest(vat=vat, country=country, rate=rate):
                tree = self._tree()
                tree.find("{*}InvoiceNumber").text = f"TEST-LAND-{country}-{rate}"
                biller = tree.find("{*}Biller")
                biller.find("{*}VATIdentificationNumber").text = vat
                biller.find("{*}Address/{*}Country").set("CountryCode", country)
                biller.find("{*}Address/{*}Email").text = self.vendor.email
                self.vendor.vat = vat if vat != "ATU00000000" else False
                for tax in tree.findall(".//{*}TaxItem"):
                    set_tax(tax, "60.00", rate, category, amount)
                set_totals(tree, f"{60 + float(amount):.2f}")
                bill = self._bill(tree)
                self.assertEqual(bill.partner_id, self.vendor)
                self.assertEqual(bill.amount_total, 60 + float(amount))
                notes = " ".join(bill.message_ids.mapped("body"))
                self.assertEqual("Foreign VAT" in notes, reported)
                self.assertEqual(bill.state, "draft" if reported else "posted")

    def test_only_zero_rate_tax_for_acquisitions_requires_review(self):
        taxes = self.env["account.tax"].with_company(self.receiver)
        acquisition = self.chart.with_company(self.receiver).ref(
            "account_tax_template_purchase_eu_0_code071"
        )
        others = taxes.search(
            [
                *taxes._check_company_domain(self.receiver),
                ("type_tax_use", "=", "purchase"),
                ("amount_type", "=", "percent"),
                ("amount", "=", 0),
                ("id", "!=", acquisition.id),
            ]
        )
        others.active = False
        self._autopost()
        tree = self._tree()
        for tax in tree.findall(".//{*}TaxItem"):
            set_tax(tax, "60.00", "0", "E", "0.00")
        set_totals(tree, "60.00")
        bill = self._bill(tree)
        self.assertEqual(bill.invoice_line_ids.tax_ids, acquisition)
        self.assertEqual(bill.state, "draft")
        notes = " ".join(bill.message_ids.mapped("body"))
        self.assertIn("intra-Community acquisitions", notes)

    def test_other_taxes_require_review(self):
        tree = self._tree()
        ns = f"{{{etree.QName(tree).namespace}}}"
        # The sum is zero, so only the taxes themselves stop the posting.
        for amount in ("5.00", "-5.00"):
            other = etree.SubElement(tree.find("{*}Tax"), ns + "OtherTax")
            etree.SubElement(other, ns + "TaxAmount").text = amount
            etree.SubElement(other, ns + "Comment").text = "Testabgabe"
        self._autopost()
        bill = self._bill(tree)
        self.assertEqual(bill.state, "draft")
        notes = " ".join(bill.message_ids.mapped("body"))
        self.assertIn("Other invoice taxes require manual review", notes)
        self.assertNotIn("differ", notes)

    def _add(self, tree, before, xml):
        """Insert a snippet before the first element with the given name."""
        namespace = etree.QName(tree).namespace
        node = etree.fromstring(xml.replace(">", f' xmlns="{namespace}">', 1))
        tree.find("{*}" + before).addprevious(node)

    def test_cancelled_document_and_copy_require_review(self):
        self._autopost()
        tree = self._tree()
        self._add(
            tree,
            "Delivery",
            "<CancelledOriginalDocument><InvoiceNumber>TEST-4711</InvoiceNumber>"
            "<InvoiceDate>2025-01-02</InvoiceDate></CancelledOriginalDocument>",
        )
        bill = self._bill(tree)
        self.assertEqual(bill.state, "draft")
        notes = " ".join(bill.message_ids.mapped("body"))
        self.assertIn("This bill cancels TEST-4711 of 2025-01-02", notes)
        self.assertIn("reverse the earlier one, do not pay both", notes)

        tree = self._tree()
        tree.find("{*}InvoiceNumber").text = "TEST-KOPIE"
        tree.set("IsDuplicate", "true")
        bill = self._bill(tree)
        self.assertEqual(bill.state, "draft")
        self.assertIn("as a copy", " ".join(bill.message_ids.mapped("body")))

    def test_cancelling_credit_note_tells_both_cases(self):
        """The cancelled document may be a bill or an earlier credit note."""
        for document_type, sign, cancelled_type in (
            ("CreditMemo", "", ""),
            ("Invoice", "-", "<DocumentType>Invoice</DocumentType>"),
            ("CreditMemo", "", "<DocumentType>CreditMemo</DocumentType>"),
        ):
            with self.subTest(document_type=document_type, cancelled=cancelled_type):
                tree = self._tree()
                tree.set("DocumentType", document_type)
                item = tree.find(".//{*}ListLineItem")
                item.remove(item.find("{*}ReductionAndSurchargeListLineItemDetails"))
                item.find("{*}UnitPrice").text = "60.00"
                item.find("{*}Quantity").text = f"{sign}2"
                item.find("{*}LineItemAmount").text = f"{sign}60.00"
                for tax in tree.findall(".//{*}TaxItem"):
                    set_tax(tax, f"{sign}60.00", "20", "S", f"{sign}12.00")
                set_totals(tree, f"{sign}72.00")
                self._add(
                    tree,
                    "Delivery",
                    "<CancelledOriginalDocument><InvoiceNumber>TEST-4711"
                    "</InvoiceNumber><InvoiceDate>2025-01-02</InvoiceDate>"
                    f"{cancelled_type}</CancelledOriginalDocument>",
                )
                bill = self._bill(tree)
                self.assertEqual((bill.move_type, bill.amount_total), ("in_refund", 72))
                self.assertTrue(bill.l10n_at_ebi_requires_review)
                notes = " ".join(bill.message_ids.mapped("body"))
                self.assertIn("do not reverse the bill as well", notes)
                self.assertIn("this one replaces it: reverse the earlier one", notes)

    def test_credit_note_shows_related_document(self):
        self._autopost()
        tree = self._tree()
        tree.set("DocumentType", "CreditMemo")
        self._add(
            tree,
            "Delivery",
            "<RelatedDocument><InvoiceNumber>TEST-4711</InvoiceNumber>"
            "</RelatedDocument>",
        )
        bill = self._bill(tree)
        self.assertEqual((bill.move_type, bill.state), ("in_refund", "posted"))
        notes = " ".join(bill.message_ids.mapped("body"))
        self.assertIn("Refers to the document TEST-4711", notes)

    def test_other_payment_methods_are_noted(self):
        """They are no reason to stop the automatic posting, so ask for no check."""
        self._autopost()
        for xml, text in (
            (
                "<PaymentMethod><SEPADirectDebit><MandateReference>TEST-M-01"
                "</MandateReference><DebitCollectionDate>2025-01-15"
                "</DebitCollectionDate></SEPADirectDebit></PaymentMethod>",
                "the supplier collects the amount (date: 2025-01-15, "
                "mandate: TEST-M-01)",
            ),
            (
                "<PaymentMethod><NoPayment/></PaymentMethod>",
                "no payment is expected",
            ),
            (
                "<PaymentMethod><Comment>Testzahlung bar</Comment><OtherPayment/>"
                "</PaymentMethod>",
                "(comment: Testzahlung bar)",
            ),
            (
                "<PaymentMethod><PaymentCard><PrimaryAccountNumber>TEST"
                "</PrimaryAccountNumber></PaymentCard></PaymentMethod>",
                "Paid by card according to the XML",
            ),
        ):
            with self.subTest(text=text):
                tree = self._tree()
                method = tree.find("{*}PaymentMethod")
                self._add(tree, "PaymentMethod", xml)
                tree.remove(method)
                tree.find("{*}InvoiceNumber").text = f"TEST-ZAHLUNG-{len(xml)}"
                bill = self._bill(tree)
                notes = " ".join(bill.message_ids.mapped("body"))
                self.assertIn(text, notes)
                self.assertNotIn("Check", notes)
                self.assertEqual(bill.state, "posted")

    def test_recipient_without_vat_number_is_checked_by_name(self):
        self.receiver.partner_id.vat = "ATU23456784"
        self._autopost()
        for name, reported in (
            ("Testfirma Wolkenwerk GmbH", False),
            ("Testfirma Nebelwerk GmbH", True),
        ):
            with self.subTest(name=name):
                tree = self._tree()
                tree.find("{*}InvoiceNumber").text = name
                recipient = tree.find("{*}InvoiceRecipient")
                recipient.find("{*}VATIdentificationNumber").text = "ATU00000000"
                recipient.find("{*}Address/{*}Name").text = name
                bill = self._bill(tree)
                notes = " ".join(bill.message_ids.mapped("body"))
                self.assertEqual("is addressed to" in notes, reported)
                self.assertEqual(bill.state, "draft" if reported else "posted")

    def test_supplier_found_by_email_only_requires_review(self):
        self.vendor.vat = False
        self._autopost()
        tree = self._tree()
        tree.find("{*}Biller/{*}VATIdentificationNumber").text = "ATU87654324"
        tree.find("{*}Biller/{*}Address/{*}Email").text = self.vendor.email
        bill = self._bill(tree)
        self.assertEqual(bill.partner_id, self.vendor)
        self.assertEqual(bill.state, "draft")
        notes = " ".join(bill.message_ids.mapped("body"))
        self.assertIn("was only found by email or name", notes)

    def test_removed_supplier_of_draft_is_reported(self):
        draft = self._new_draft(partner_id=self.vendor.id)
        tree = self._tree()
        tree.find("{*}Biller/{*}VATIdentificationNumber").text = "ATU87654324"
        attachment = self._attachment(etree.tostring(tree))
        self.assertTrue(draft._check_and_decode_attachment(attachment))
        self.assertFalse(draft.partner_id)
        notes = " ".join(draft.message_ids.mapped("body"))
        self.assertIn("of the draft was removed", notes)

    def test_prepaid_bill_is_marked(self):
        for prepaid, payable in (("72.00", "0.00"), ("100.00", "-28.00")):
            with self.subTest(prepaid=prepaid):
                tree = self._tree()
                tree.find("{*}InvoiceNumber").text = f"TEST-BEZAHLT-{prepaid}"
                tree.remove(tree.find("{*}PaymentMethod"))
                xml = "<PaymentMethod><SEPADirectDebit/></PaymentMethod>"
                self._add(tree, "PaymentConditions", xml)
                xml = f"<PrepaidAmount>{prepaid}</PrepaidAmount>"
                self._add(tree, "PayableAmount", xml)
                tree.find("{*}PayableAmount").text = payable
                bill = self._bill(tree)
                self.assertEqual(
                    (bill.move_type, bill.amount_total), ("in_invoice", 72)
                )
                notes = " ".join(bill.message_ids.mapped("body"))
                self.assertIn("nothing is left to pay", notes)
                self.assertIn("totals differ for Payable amount", notes)
                self.assertNotIn("Direct debit", notes)
                self.assertTrue(bill.l10n_at_ebi_requires_review)
                bill.action_post()
                self.assertEqual(bill.state, "posted")

    def test_payable_difference_prevents_autopost(self):
        self._autopost()
        prepaid = "<PrepaidAmount>12.00</PrepaidAmount>"
        for payable, xml in (("71.99", None), ("60.00", prepaid)):
            with self.subTest(payable=payable):
                tree = self._tree()
                tree.find("{*}InvoiceNumber").text = f"TEST-OFFEN-{payable}"
                tree.find("{*}PayableAmount").text = payable
                if xml:
                    self._add(tree, "PayableAmount", xml)
                bill = self._bill(tree)
                notes = " ".join(bill.message_ids.mapped("body"))
                self.assertIn("totals differ for Payable amount", notes)
                self.assertEqual(bill.state, "draft")

    def test_zero_rate_tax_of_fiscal_position_is_used(self):
        chart = self.chart.with_company(self.receiver)
        tax = chart.ref("account_tax_template_purchase_correct_code063")
        position = self._map_purchase_tax(tax)
        self._autopost()
        tree = self._tree()
        for item in tree.findall(".//{*}TaxItem"):
            set_tax(item, "60.00", "0", "E", "0.00")
        set_totals(tree, "60.00")
        bill = self._bill(tree)
        self.assertEqual(bill.fiscal_position_id, position)
        self.assertEqual(bill.invoice_line_ids.tax_ids, tax)
        self.assertEqual(bill.state, "posted")

    def test_german_messages_can_be_formatted(self):
        """Otherwise Odoo shows the English text and logs an error."""
        for entry in polib.pofile(file_path(f"{MODULE}/i18n/de.po")):
            names = re.findall(r"%\((\w+)\)s", entry.msgid)
            args = dict.fromkeys(names, "x") or ("x",) * entry.msgid.count("%s")
            if args:
                with self.subTest(msgid=entry.msgid):
                    self.assertTrue(entry.msgid % args)
                    self.assertTrue(entry.msgstr % args)
