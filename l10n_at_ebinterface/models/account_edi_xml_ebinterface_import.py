# Copyright 2026 ffriedolin
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

import re
from collections import defaultdict
from datetime import date
from math import isfinite

from lxml import etree
from markupsafe import Markup
from stdnum import iban

from odoo import Command, models
from odoo.exceptions import UserError
from odoo.tools import format_amount

from odoo.addons.account_edi_ubl_cii.models.account_edi_common import (
    UOM_TO_UNECE_CODE,
)
from odoo.addons.base.models.res_bank import sanitize_account_number

from .account_edi_xml_ebinterface import (
    NAMESPACES,
    normalize_vat,
    product_lines,
    schema_error,
)

UNIT = "uom.product_uom_unit"
UNECE_CODE_TO_UOM = {code: xmlid for xmlid, code in UOM_TO_UNECE_CODE.items()}
# Other usual codes for pieces
UNECE_CODE_TO_UOM |= dict.fromkeys(("EA", "H87", "PCE", "STK"), UNIT)
# VAT numbers of Greece and Northern Ireland do not start with the country code.
VAT_PREFIX_TO_COUNTRY = {"EL": "GR", "XI": "GB"}


def _find(node, path):
    return node.find(path, namespaces={"": etree.QName(node).namespace})


def _findall(node, path):
    return node.findall(path, namespaces={"": etree.QName(node).namespace})


def _text(node, path):
    child = _find(node, path)
    return (child.text or "").strip() if child is not None else ""


def _attribute(node, path, name):
    child = _find(node, path)
    return child.get(name, "") if child is not None else ""


def _number(value, default=None):
    if value:
        try:
            number = float(value)
        except ValueError:
            return default
        if isfinite(number):
            return number
    return default


def _date(value):
    if value:
        try:
            return date.fromisoformat(value[:10])
        except ValueError:
            return None


def _simplify_name(name):
    return re.sub(r"[\W_]", "", name or "").casefold()


class AccountEdiXmlEbinterfaceImport(models.AbstractModel):
    _inherit = "account.edi.xml.ebinterface"

    def _import_ebinterface_invoice(self, invoice, file_data, new=False):
        if invoice.journal_id.type != "purchase" or invoice.state != "draft":
            return False
        tree = file_data["xml_tree"]
        if reason := invoice._get_l10n_at_ebi_type_reason(tree):
            # Without system rights and by email, Odoo stores XML as plain text and
            # counts the file as imported even if this method returns False.
            invoice._l10n_at_ebi_report_skipped(file_data.get("filename"), reason)
            return False

        self = self.with_company(invoice.company_id)
        invoice = invoice.with_company(invoice.company_id)
        version = NAMESPACES[etree.QName(tree).namespace].replace("p", ".")
        logs = []
        # Notes for the chatter that need no review.
        notes = []
        if error := schema_error(tree):
            logs.append(
                self.env._(
                    "ebInterface %(version)s XSD validation: %(error)s",
                    version=version,
                    error=error,
                )
            )

        if tree.get("ManualProcessing", "").strip() in ("true", "1"):
            logs.append(self.env._("The supplier requests manual processing."))
        self._check_ebinterface_recipient(invoice, tree, logs)

        gross = _number(_text(tree, "TotalGrossAmount"), 0.0)
        payable = _number(_text(tree, "PayableAmount"), gross)
        # After prepayments, the payable amount of an ordinary bill can be negative.
        sign = -1 if (gross or payable) < 0 else 1
        is_refund = (tree.get("DocumentType") == "CreditMemo") != (sign < 0)
        self._check_ebinterface_references(tree, sign, is_refund, logs, notes)
        if not is_refund:
            self._note_ebinterface_payment_method(tree, sign * payable, notes)
        # The type and the supplier compute the bank account again.
        previous_bank = invoice.partner_bank_id
        with invoice._get_edi_creation() as invoice:
            invoice.move_type = "in_refund" if is_refund else "in_invoice"
            self._fill_ebinterface_bill(invoice, tree, sign, logs, notes, previous_bank)
        taxes = self._get_ebinterface_xml_taxes(tree, sign, invoice.currency_id)
        # The tolerance counts the lines of the XML, not the added rounding lines.
        lines = self._get_ebinterface_lines_by_rate(invoice)
        counts = {rate: len(rate_lines) for rate, rate_lines in lines.items()}
        # The booked amounts are known after the first synchronisation, also with
        # global rounding. As Odoo does for UBL, taxes are corrected afterwards.
        with invoice._get_edi_creation() as invoice:
            self._add_ebinterface_rounding_lines(invoice, taxes, notes, counts)
        with invoice._get_edi_creation() as invoice:
            self._correct_ebinterface_tax_amounts(invoice, taxes, notes, counts)
        self._check_ebinterface_import_lines(invoice, tree, sign, taxes, logs)
        self._check_ebinterface_vat(invoice, tree, sign, taxes, logs)
        self._check_ebinterface_foreign_vat(invoice, tree, logs)
        self._note_ebinterface_due_date(invoice, tree, notes)

        self._fill_ebinterface_bill_extra(invoice, tree, sign, logs)
        self._check_ebinterface_import_totals(invoice, tree, sign, logs)
        body = Markup("<strong>%s</strong>") % self.env._(
            "Imported electronic invoice (ebInterface %s).", version
        )
        if logs or invoice.l10n_at_ebi_requires_review:
            invoice._l10n_at_ebi_set_review(bool(logs))
        if logs or notes:
            body += Markup("<ul>%s</ul>") % Markup().join(
                Markup("<li>%s</li>") % log for log in logs + notes
            )
        invoice.message_post(body=body, subtype_xmlid="mail.mt_note")
        return True

    def _check_ebinterface_references(self, tree, sign, is_refund, logs, notes):
        """Report cancelled and related documents, copies and negative credit notes."""
        cancelled = _find(tree, "CancelledOriginalDocument")
        if cancelled is not None:
            number = _text(cancelled, "InvoiceNumber")
            cancelled_date = _text(cancelled, "InvoiceDate")
            # The XML does not always state the type of the earlier document.
            if is_refund:
                logs.append(
                    self.env._(
                        "This credit note cancels %(number)s of %(date)s. If that is a "
                        "bill in Odoo, the credit note already balances it: do not "
                        "reverse the bill as well. If that is an earlier credit note, "
                        "this one replaces it: reverse the earlier one.",
                        number=number,
                        date=cancelled_date,
                    )
                )
            else:
                logs.append(
                    self.env._(
                        "This bill cancels %(number)s of %(date)s. If that is a bill "
                        "in Odoo, this one replaces it: reverse the earlier one, do "
                        "not pay both. If that is a credit note, this bill already "
                        "balances it: do not reverse the credit note as well.",
                        number=number,
                        date=cancelled_date,
                    )
                )
        if tree.get("IsDuplicate", "").strip() in ("true", "1"):
            logs.append(
                self.env._(
                    "The supplier marked this document as a copy. Check whether the "
                    "original is already entered."
                )
            )
        if tree.get("DocumentType") == "CreditMemo" and sign < 0:
            logs.append(
                self.env._(
                    "The credit note has a negative amount. By the ebInterface rules "
                    "it was imported as a bill to pay. Check whether the supplier "
                    "meant a credit."
                )
            )
        for related in _findall(tree, "RelatedDocument"):
            notes.append(
                self.env._(
                    "Refers to the document %(number)s of %(date)s.",
                    number=_text(related, "InvoiceNumber"),
                    date=_text(related, "InvoiceDate") or "-",
                )
            )

    def _note_ebinterface_payment_method(self, tree, payable, notes):
        """Tell that a bill is not paid by bank transfer."""
        if payable <= 0:
            # Paid in advance, the supplier may even owe money.
            notes.append(
                self.env._(
                    "According to the XML, nothing is left to pay. Do not pay the bill "
                    "by bank transfer."
                )
            )
            return
        debit = _find(tree, "PaymentMethod/SEPADirectDebit")
        if debit is not None:
            notes.append(
                self.env._(
                    "Direct debit: the supplier collects the amount (date: %(date)s, "
                    "mandate: %(mandate)s). Do not pay it by bank transfer.",
                    date=_text(debit, "DebitCollectionDate") or "-",
                    mandate=_text(debit, "MandateReference") or "-",
                )
            )
        elif _find(tree, "PaymentMethod/PaymentCard") is not None:
            notes.append(
                self.env._("Paid by card according to the XML. Do not pay it again.")
            )
        elif _find(tree, "PaymentMethod/NoPayment") is not None:
            notes.append(self.env._("According to the XML, no payment is expected."))
        elif _find(tree, "PaymentMethod/OtherPayment") is not None:
            notes.append(
                self.env._(
                    "The XML states another payment method than a bank transfer "
                    "(comment: %s).",
                    _text(tree, "PaymentMethod/Comment") or "-",
                )
            )

    def _check_ebinterface_recipient(self, invoice, tree, logs):
        vat = normalize_vat(_text(tree, "InvoiceRecipient/VATIdentificationNumber"))
        # Users of a branch may have no access to the parent company.
        companies = invoice.company_id.sudo().parent_ids
        positions = (
            self.env["account.fiscal.position"]
            .sudo()
            .with_context(active_test=False)
            .search(
                [
                    ("company_id", "in", companies.ids),
                    ("foreign_vat", "!=", False),
                ]
            )
        )
        own_vats = {
            normalize_vat(number)
            for number in [
                *companies.partner_id.mapped("vat"),
                *positions.mapped("foreign_vat"),
            ]
        } - {""}
        if vat and own_vats and vat not in own_vats:
            logs.append(
                self.env._("The invoice is addressed to another VAT number: %s", vat)
            )
        recipient = _text(tree, "InvoiceRecipient/Address/Name")
        if not vat and recipient:
            # Small invoices need no VAT number of the recipient, only the name is left.
            name = _simplify_name(recipient)
            own_names = {
                _simplify_name(own_name)
                for own_name in [
                    *companies.mapped("name"),
                    *companies.partner_id.mapped("name"),
                ]
            } - {""}
            if not any(name in own_name or own_name in name for own_name in own_names):
                logs.append(
                    self.env._(
                        "The invoice has no VAT number of the recipient and is "
                        "addressed to '%s'. Check whether it is for this company.",
                        recipient,
                    )
                )

    def _retrieve_ebinterface_supplier(self, invoice, tree, logs):
        raw_vat = _text(tree, "Biller/VATIdentificationNumber")
        vat = normalize_vat(raw_vat)
        name = _text(tree, "Biller/Address/Name")
        email = _text(tree, "Biller/Address/Email") or _text(
            tree, "Biller/Contact/Email"
        )
        partner = self.env["res.partner"]._retrieve_partner(
            vat=raw_vat if vat else None,
            email=email,
            name=name,
            company=invoice.company_id,
        )
        if vat and vat != raw_vat and not partner.vat:
            # Other spelling of the VAT number, for example with hyphens.
            partner = (
                self.env["res.partner"]._retrieve_partner(
                    vat=vat, company=invoice.company_id
                )
                or partner
            )
        partner_vat = normalize_vat(partner.vat)
        if vat and partner_vat:
            # National numbers have no country prefix.
            code = _attribute(tree, "Biller/Address/Country", "CountryCode")
            vat, partner_vat = (
                number if number[:2].isalpha() else country + number
                for number, country in (
                    (vat, code),
                    (partner_vat, partner.country_id.code or code),
                )
            )
        if vat and partner_vat and vat != partner_vat:
            logs.append(
                self.env._(
                    "'%(partner)s' has another VAT number than the supplier in the "
                    "XML (%(vat)s).",
                    partner=partner.display_name,
                    vat=raw_vat,
                )
            )
            partner = partner.browse()
        elif vat and partner and not partner_vat:
            logs.append(
                self.env._(
                    "'%(partner)s' was only found by email or name. If it is the "
                    "supplier, enter the VAT number of the XML there (%(vat)s).",
                    partner=partner.display_name,
                    vat=raw_vat,
                )
            )
        if not partner:
            logs.append(
                self.env._("No supplier was found for '%s'.", name or raw_vat or email)
            )
        return partner

    def _fill_ebinterface_bill(self, invoice, tree, sign, logs, notes, previous_bank):
        partner = self._retrieve_ebinterface_supplier(invoice, tree, logs)
        if invoice.partner_id and not partner:
            logs.append(
                self.env._(
                    "The supplier '%s' of the draft was removed, it does not match the "
                    "XML. Select the right supplier.",
                    invoice.partner_id.display_name,
                )
            )
        invoice.partner_id = partner

        values = {"ref": _text(tree, "InvoiceNumber") or False}
        if not values["ref"]:
            # Without number, Odoo can't find duplicates.
            logs.append(self.env._("The invoice number is missing."))
        if invoice_date := _date(_text(tree, "InvoiceDate")):
            values["invoice_date"] = invoice_date
        if delivery_date := _date(_text(tree, "Delivery/Date")):
            values["delivery_date"] = delivery_date
        due_date = _date(_text(tree, "PaymentConditions/DueDate"))
        if due_date and not invoice.invoice_payment_term_id:
            # The payment term of the supplier takes precedence.
            values["invoice_date_due"] = due_date
        if currency_code := tree.get("InvoiceCurrency", "").strip():
            currency = (
                self.env["res.currency"]
                .with_context(active_test=False)
                .search([("name", "=", currency_code)], limit=1)
            )
            if currency:
                values["currency_id"] = currency.id
                if not currency.active:
                    logs.append(self.env._("Currency '%s' is inactive.", currency_code))
            else:
                logs.append(self.env._("Unknown currency '%s'.", currency_code))

        bank_path = "PaymentMethod/UniversalBankTransaction"
        if reference := _text(tree, f"{bank_path}/PaymentReference"):
            values["payment_reference"] = reference
        elif invoice.payment_reference:
            # Left from a file imported before, or entered by hand
            if invoice.ref and invoice.ref != values["ref"]:
                logs.append(
                    self.env._(
                        "The XML has no payment reference. '%(reference)s' belonged to "
                        "%(number)s and was removed.",
                        reference=invoice.payment_reference,
                        number=invoice.ref,
                    )
                )
                values["payment_reference"] = False
            else:
                logs.append(
                    self.env._(
                        "The payment reference '%s' of the draft is not in the XML. "
                        "Check it before paying.",
                        invoice.payment_reference,
                    )
                )
        if partner and invoice.move_type == "in_invoice":
            accounts = _findall(tree, f"{bank_path}/BeneficiaryAccount")
            if bank := self._import_ebinterface_bank(
                invoice, accounts, logs, notes, previous_bank
            ):
                values["partner_bank_id"] = bank.id
        invoice.write(values)
        lines = [
            Command.create(self._get_ebinterface_import_line(invoice, line, sign, logs))
            for line in _findall(tree, "Details/ItemList/ListLineItem")
        ]
        lines += self._get_ebinterface_document_adjustments(invoice, tree, sign, logs)
        invoice.invoice_line_ids = [Command.clear(), *lines]
        self._log_ebinterface_unmapped_amounts(tree, invoice.currency_id, logs)
        for discount in _findall(tree, "PaymentConditions/Discount"):
            # The amount takes precedence over the percentage.
            percentage = _text(discount, "Percentage")
            logs.append(
                self.env._(
                    "Early payment discount until %(date)s: %(discount)s",
                    date=_text(discount, "PaymentDate"),
                    discount=_text(discount, "Amount") or f"{percentage} %",
                )
            )

    def _is_ebinterface_rounding(self, currency, difference, count):
        # One cent and half a cent for each rounded line, at most one unit. In
        # currencies without cents, only a difference of zero is left.
        tolerance = min(0.01 + 0.005 * count, 1.0)
        return not currency.is_zero(difference) and abs(difference) <= tolerance

    def _get_ebinterface_xml_taxes(self, tree, sign, currency):
        """Return {rate: (base, tax)} of the VAT breakdown in the XML."""
        taxes = {}
        for item in _findall(tree, "Tax/TaxItem"):
            if rate := _number(_text(item, "TaxPercent")):
                base, tax = taxes.get(rate, (0.0, 0.0))
                base += sign * _number(_text(item, "TaxableAmount"), 0.0)
                tax += sign * self._get_ebinterface_import_tax_amount(item, currency)
                taxes[rate] = base, tax
        return taxes

    def _get_ebinterface_lines_by_rate(self, invoice):
        """Return the invoice lines of each VAT rate, without 0% and reverse charge."""
        lines = defaultdict(self.env["account.move.line"].browse)
        for line in product_lines(invoice):
            for tax in line.tax_ids:
                if tax.amount and not tax.has_negative_factor:
                    lines[tax.amount] |= line
        return lines

    def _get_ebinterface_tax_lines(self, invoice, rate):
        """Return the VAT lines of a rate, without reverse charge."""
        return invoice.line_ids.filtered(
            lambda line: line.tax_line_id.amount == rate
            and not line.tax_line_id.has_negative_factor
        )

    def _add_ebinterface_rounding_lines(self, invoice, taxes, notes, counts):
        """Add a line for a small difference of the base of a VAT rate.

        Suppliers often round the VAT breakdown in another way than Odoo, by cents.
        Larger differences are reported by the checks of the import.
        """
        currency = invoice.currency_id
        lines_by_rate = self._get_ebinterface_lines_by_rate(invoice)
        rounding = []
        for rate, (base, _tax) in taxes.items():
            lines = lines_by_rate[rate]
            tax = lines.tax_ids
            if len(tax) != 1 or tax.amount_type != "percent":
                continue
            booked = invoice.direction_sign * sum(lines.mapped("amount_currency"))
            difference = currency.round(base - booked)
            if not self._is_ebinterface_rounding(
                currency, difference, counts.get(rate, 0)
            ):
                continue
            price = difference
            if tax.price_include:
                price *= 1 + tax.amount / 100
            biggest = max(lines, key=lambda line: abs(line.price_subtotal))
            rounding.append(
                Command.create(
                    {
                        "name": self.env._("Rounding difference (ebInterface)"),
                        "quantity": 1,
                        "price_unit": price,
                        "account_id": biggest.account_id.id,
                        "analytic_distribution": biggest.analytic_distribution,
                        "tax_ids": [Command.set(lines.tax_ids.ids)],
                    }
                )
            )
            notes.append(
                self.env._(
                    "Rounding difference of %(amount)s added for %(rate)s%% VAT.",
                    amount=format_amount(self.env, difference, currency),
                    rate=rate,
                )
            )
        if rounding:
            invoice.invoice_line_ids = rounding

    def _correct_ebinterface_tax_amounts(self, invoice, taxes, notes, counts):
        """Use the VAT of the XML if it differs by cents, like Odoo for UBL."""
        currency = invoice.currency_id
        direction = invoice.direction_sign
        for rate, (_base, tax) in taxes.items():
            tax_lines = self._get_ebinterface_tax_lines(invoice, rate)
            if len(tax_lines.tax_line_id) != 1:
                continue
            difference = currency.round(
                tax - direction * sum(tax_lines.mapped("amount_currency"))
            )
            if not self._is_ebinterface_rounding(
                currency, difference, counts.get(rate, 0)
            ):
                continue
            tax_lines[0].amount_currency += direction * difference
            notes.append(
                self.env._(
                    "VAT of %(rate)s%% adjusted by %(amount)s to the XML. After a "
                    "change of accounts, prices or taxes of the lines, Odoo computes "
                    "it again: then correct the VAT amount by hand.",
                    amount=format_amount(self.env, difference, currency),
                    rate=rate,
                )
            )

    def _check_ebinterface_vat(self, invoice, tree, sign, taxes, logs):
        """VAT for each rate, VAT categories and the VAT in the accounting currency."""
        currency = invoice.currency_id
        for rate, (_base, tax) in taxes.items():
            tax_lines = self._get_ebinterface_tax_lines(invoice, rate)
            booked = invoice.direction_sign * sum(tax_lines.mapped("amount_currency"))
            if currency.compare_amounts(tax, booked):
                logs.append(
                    self.env._(
                        "The VAT of %(rate)s%% differs (XML: %(xml)s, Odoo: %(odoo)s).",
                        rate=rate,
                        xml=format_amount(self.env, tax, currency),
                        odoo=format_amount(self.env, booked, currency),
                    )
                )

        def categories(path):
            return {
                (
                    _number(_text(item, "TaxPercent"), 0.0),
                    _attribute(item, "TaxPercent", "TaxCategoryCode"),
                )
                for item in _findall(tree, path)
            }

        lines = categories("Details/ItemList/ListLineItem/TaxItem") | categories(
            "ReductionAndSurchargeDetails/*/TaxItem"
        )
        if lines and lines != categories("Tax/TaxItem"):
            logs.append(
                self.env._(
                    "The VAT rates or categories of the lines differ from the VAT "
                    "breakdown."
                )
            )
        company_currency = invoice.company_currency_id
        amounts = [
            node
            for node in _findall(tree, "Tax/TaxItem/AccountingCurrencyAmount")
            if node.get("Currency") == company_currency.name
        ]
        if amounts and currency != company_currency:
            expected = sign * sum(_number(node.text, 0.0) for node in amounts)
            if company_currency.compare_amounts(
                expected, abs(invoice.amount_tax_signed)
            ):
                logs.append(
                    self.env._(
                        "The VAT in %(currency)s differs "
                        "(XML: %(xml)s, Odoo: %(odoo)s).",
                        currency=company_currency.name,
                        xml=format_amount(self.env, expected, company_currency),
                        odoo=format_amount(
                            self.env, abs(invoice.amount_tax_signed), company_currency
                        ),
                    )
                )

    def _check_ebinterface_foreign_vat(self, invoice, tree, logs):
        """Report VAT of another country: only the rate selects the tax in Odoo."""
        vat = normalize_vat(_text(tree, "Biller/VATIdentificationNumber"))
        code = _attribute(tree, "Biller/Address/Country", "CountryCode")
        if vat[:2].isalpha():
            code = vat[:2]
        code = VAT_PREFIX_TO_COUNTRY.get(code, code)
        country = invoice.tax_country_id
        if not code or code == country.code:
            return
        rates = set()
        for item in [
            *_findall(tree, "Tax/TaxItem"),
            *_findall(tree, "Details/ItemList/ListLineItem/TaxItem"),
        ]:
            # Reverse charge and acquisitions are taxed by the recipient.
            category = _attribute(item, "TaxPercent", "TaxCategoryCode")
            if category not in ("AE", "K", "O"):
                rates.add(_number(_text(item, "TaxPercent"), 0.0))
        if rates := sorted(rates - {0.0}):
            logs.append(
                self.env._(
                    "Foreign VAT: the supplier (%(supplier)s) charges %(rates)s%% VAT. "
                    "VAT of another country is no input tax in %(country)s. Check the "
                    "taxes of the lines before posting.",
                    supplier=vat or code,
                    rates=", ".join(f"{rate:g}" for rate in rates),
                    country=country.name,
                )
            )

    def _note_ebinterface_due_date(self, invoice, tree, notes):
        due_date = _date(_text(tree, "PaymentConditions/DueDate"))
        if (
            due_date
            and invoice.invoice_payment_term_id
            and invoice.invoice_date_due != due_date
        ):
            notes.append(
                self.env._(
                    "The XML states the due date %(date)s. The payment term "
                    "'%(term)s' of the supplier is kept.",
                    date=due_date,
                    term=invoice.invoice_payment_term_id.display_name,
                )
            )

    def _fill_ebinterface_bill_extra(self, invoice, tree, sign, logs):
        """Hook for glue modules that fill fields of other modules.

        Messages added to ``logs`` prevent the automatic posting of the bill.
        """

    def _check_ebinterface_import_lines(self, invoice, tree, sign, taxes, logs):
        """Compare the lines as they are stored, and the VAT breakdown."""
        currency = invoice.currency_id
        items = _findall(tree, "Details/ItemList/ListLineItem")
        for item, line in zip(items, product_lines(invoice).sorted("id"), strict=False):
            amount = _number(_text(item, "LineItemAmount"))
            other_tax = _find(
                item,
                "ReductionAndSurchargeListLineItemDetails/OtherVATableTaxListLineItem",
            )
            if (
                amount is not None
                and other_tax is None
                and currency.compare_amounts(sign * amount, line.price_subtotal)
            ):
                logs.append(
                    self.env._(
                        "The amount of '%s' differs from quantity and price.", line.name
                    )
                )

        lines = self._get_ebinterface_lines_by_rate(invoice)
        if taxes and any(
            currency.compare_amounts(
                taxes.get(rate, (0.0, 0.0))[0],
                invoice.direction_sign * sum(lines[rate].mapped("amount_currency")),
            )
            for rate in taxes.keys() | lines.keys()
        ):
            logs.append(self.env._("The VAT breakdown differs from the invoice lines."))

    def _import_ebinterface_bank(self, invoice, accounts, logs, notes, previous_bank):
        banks = self.env["res.partner.bank"]
        known = banks.search(
            [
                *banks._check_company_domain(invoice.company_id),
                ("partner_id", "child_of", invoice.commercial_partner_id.id),
            ]
        )
        unknown = []
        blocked = []
        # Also archived accounts and those of other companies.
        all_banks = banks.sudo().with_context(active_test=False)
        all_banks = all_banks.search(
            [("partner_id", "child_of", invoice.commercial_partner_id.id)]
        )
        for account in accounts:
            number = _text(account, "IBAN")
            if not number:
                if _text(account, "BankAccountNr"):
                    logs.append(self.env._("The supplier's bank account has no IBAN."))
                continue
            if not iban.is_valid(number):
                logs.append(self.env._("The supplier's IBAN is invalid."))
                continue
            sanitized = sanitize_account_number(number)
            if known and sanitized not in known.mapped("sanitized_acc_number"):
                # Invoices with a changed IBAN are a usual fraud: the bill keeps the
                # stored account, only the user adds another one.
                if sanitized in all_banks.mapped("sanitized_acc_number"):
                    blocked.append(number)
                else:
                    unknown.append(number)
                continue
            try:
                with self.env.cr.savepoint():
                    bank = banks._find_or_create_bank_account(
                        account_number=number,
                        partner=invoice.commercial_partner_id,
                        company=invoice.company_id,
                    )
            except UserError as error:
                logs.append(
                    self.env._("Could not import supplier bank account: %s", error)
                )
                continue
            if not bank:
                blocked.append(number)
            banks |= bank
        partner_name = invoice.commercial_partner_id.display_name
        # The first account of a supplier is stored.
        for bank in banks - known:
            logs.append(
                self.env._(
                    "New bank account: the IBAN %(iban)s in the XML was not stored for "
                    "'%(partner)s'. Before paying, confirm it with the supplier by a "
                    "known phone number. If it is wrong, also delete it at the "
                    "supplier.",
                    iban=bank.acc_number,
                    partner=partner_name,
                )
            )
        bank = banks.sorted(lambda bank: not bank.allow_out_payment)[:1]
        confirmed = bank in known and bank.allow_out_payment
        # Payment orders pay to the account of the bill, also if it is not trusted.
        untrusted = (bank & known).filtered(lambda bank: not bank.allow_out_payment)
        trusted = untrusted and known.filtered("allow_out_payment")
        bank = (previous_bank & trusted or trusted or bank)[:1]
        if (unknown or blocked) and not bank:
            bank = (
                previous_bank & known
                or known.sorted(lambda bank: not bank.allow_out_payment)[:1]
            )
        # No check is needed if the bill uses a confirmed account of the XML.
        for number in blocked:
            (notes if confirmed else logs).append(
                self.env._(
                    "The IBAN %s in the XML is archived or belongs to another company. "
                    "It was not used.",
                    number,
                )
            )
        for number in unknown:
            if confirmed:
                notes.append(
                    self.env._(
                        "The XML also states the IBAN %(iban)s, which is not stored "
                        "for '%(partner)s'. The bill uses the confirmed account "
                        "%(known)s.",
                        iban=number,
                        partner=partner_name,
                        known=bank.acc_number,
                    )
                )
                continue
            logs.append(
                self.env._(
                    "Unknown bank account: the IBAN %(iban)s in the XML is not stored "
                    "for '%(partner)s'. The bill keeps the account %(known)s. Confirm "
                    "the change with the supplier by a known phone number before you "
                    "enter the new IBAN at the supplier and on the bill.",
                    iban=number,
                    partner=partner_name,
                    known=bank.acc_number,
                )
            )
        if trusted:
            logs.append(
                self.env._(
                    "The IBAN %(iban)s in the XML is not trusted. The bill keeps the "
                    "confirmed account %(known)s of '%(partner)s'. Confirm the change "
                    "with the supplier by a known phone number. Then activate 'Send "
                    "Money' on the bank account of the XML and select it on the bill, "
                    "or delete it at the supplier if it is wrong.",
                    iban=untrusted.acc_number,
                    known=bank.acc_number,
                    partner=partner_name,
                )
            )
        elif untrusted and known - untrusted:
            logs.append(
                self.env._(
                    "The IBAN %(iban)s in the XML is not trusted, and '%(partner)s' "
                    "has other bank accounts. Before paying, confirm it with the "
                    "supplier by a known phone number. Then activate 'Send Money' on "
                    "the bank account, or delete it at the supplier if it is wrong.",
                    iban=bank.acc_number,
                    partner=partner_name,
                )
            )
        return bank

    def _get_ebinterface_import_line(self, invoice, line, sign, logs):
        descriptions = _findall(line, "Description")
        name = "\n".join(node.text for node in descriptions if node.text)
        quantity = _number(_text(line, "Quantity"), 1.0)
        price = _number(_text(line, "UnitPrice"))
        base_quantity = _number(_attribute(line, "UnitPrice", "BaseQuantity"))
        name = name or self.env._("Invoice line")
        if base_quantity == 0:
            logs.append(self.env._("The base quantity on '%s' is zero.", name))
        discount = 0.0
        if price is None:
            price = _number(_text(line, "LineItemAmount"), 0.0) / (quantity or 1.0)
        else:
            price /= base_quantity or 1.0
            discount = self._get_ebinterface_import_discount(
                line, quantity * price, invoice.currency_id, logs
            )

        values = self._prepare_ebinterface_import_line(
            invoice, line, name, sign * quantity, price, logs, discount=discount
        )
        xmlid = UNECE_CODE_TO_UOM.get(_attribute(line, "Quantity", "Unit"), "")
        if uom := self.env.ref(xmlid, raise_if_not_found=False):
            values["product_uom_id"] = uom.id
        return values

    def _prepare_ebinterface_import_line(
        self, invoice, line, name, quantity, price, logs, *, discount=0.0
    ):
        tax = self.env["account.tax"]
        if (rate := _number(_text(line, "TaxItem/TaxPercent"))) is not None:
            category = _attribute(line, "TaxItem/TaxPercent", "TaxCategoryCode")
            tax = self._get_ebinterface_purchase_tax(
                invoice, rate, category, logs=logs, line_name=name
            )
            if tax.price_include and not tax.has_negative_factor:
                price *= 1 + tax.amount / 100

        return {
            "name": name,
            "quantity": quantity,
            "price_unit": price,
            "discount": discount,
            "tax_ids": [Command.set(tax.ids)],
        }

    def _get_ebinterface_import_discount(self, line, base, currency, logs):
        subtotal = base
        adjustments = _findall(line, "ReductionAndSurchargeListLineItemDetails/*")
        for adjustment in adjustments:
            kind = etree.QName(adjustment).localname
            if kind not in ("ReductionListLineItem", "SurchargeListLineItem"):
                continue
            name = _text(adjustment, "Comment") or _text(line, "Description")
            amount = self._get_ebinterface_adjustment_amount(
                adjustment, name, currency, logs, default_base=subtotal
            )
            if amount is None:
                continue
            if not base and amount:
                logs.append(
                    self.env._(
                        "Could not apply '%s' to a line with a zero base.",
                        name,
                    )
                )
                continue
            sign = 1 if kind == "SurchargeListLineItem" else -1
            subtotal += sign * amount
            if len(adjustments) == 1 and base:
                percentage = _number(_text(adjustment, "Percentage"))
                if percentage is not None and not currency.compare_amounts(
                    subtotal, base * (1 + sign * percentage / 100)
                ):
                    return -sign * percentage
        return (base - subtotal) * 100 / base if base else 0.0

    def _get_ebinterface_adjustment_amount(
        self, adjustment, name, currency, logs, *, default_base=None
    ):
        # The stated amount takes precedence over base times percentage.
        amount = _number(_text(adjustment, "Amount"))
        if amount is not None:
            return amount
        base = _number(_text(adjustment, "BaseAmount"), default_base)
        percentage = _number(_text(adjustment, "Percentage"))
        if base is not None and percentage is not None:
            return currency.round(base * percentage / 100)
        logs.append(self.env._("No amount could be determined for '%s'.", name))

    def _get_ebinterface_document_adjustments(self, invoice, tree, sign, logs):
        labels = {
            "Reduction": self.env._("Invoice allowance"),
            "Surcharge": self.env._("Invoice charge"),
        }
        lines = []
        for adjustment in _findall(tree, "ReductionAndSurchargeDetails/*"):
            kind = etree.QName(adjustment).localname
            if kind not in labels:
                continue
            name = _text(adjustment, "Comment") or labels[kind]
            amount = self._get_ebinterface_adjustment_amount(
                adjustment, name, invoice.currency_id, logs
            )
            if amount is not None:
                lines.append(
                    Command.create(
                        self._prepare_ebinterface_import_line(
                            invoice,
                            adjustment,
                            name,
                            sign,
                            -amount if kind == "Reduction" else amount,
                            logs,
                        )
                    )
                )
        return lines

    def _log_ebinterface_unmapped_amounts(self, tree, currency, logs):
        line_tax_path = (
            "Details/ItemList/ListLineItem/ReductionAndSurchargeListLineItemDetails/"
            "OtherVATableTaxListLineItem"
        )
        if _find(tree, "ReductionAndSurchargeDetails/OtherVATableTax") is not None or (
            _find(tree, line_tax_path) is not None
        ):
            logs.append(
                self.env._(
                    "Additional taxes subject to VAT require manual accounting review."
                )
            )
        if _find(tree, "Details/BelowTheLineItem") is not None:
            logs.append(
                self.env._(
                    "Below-the-line items affect the payable amount and require "
                    "manual accounting review."
                )
            )
        if any(
            not currency.is_zero(self._get_ebinterface_import_tax_amount(tax, currency))
            for tax in _findall(tree, "Tax/OtherTax")
        ):
            logs.append(self.env._("Other invoice taxes require manual review."))

    def _get_ebinterface_purchase_tax(
        self, invoice, rate, category, *, logs=None, line_name=None
    ):
        taxes = self.env["account.tax"]
        if category == "O":
            return taxes
        domain = [
            *taxes._check_company_domain(invoice.company_id),
            ("country_id", "=", invoice.tax_country_id.id),
            ("type_tax_use", "=", "purchase"),
            ("amount_type", "=", "percent"),
        ]
        mapped_taxes = invoice.fiscal_position_id.tax_ids.tax_dest_id
        if category in ("AE", "K"):
            # The XML's zero percent does not identify the buyer's self-assessed rate.
            candidates = mapped_taxes.filtered_domain(domain).filtered(
                "has_negative_factor"
            )
            if invoice.tax_country_id.code == "AT":
                # The taxes of the chart tell acquisitions from reverse charge.
                part = "_purchase_eu_" if category == "K" else "_purchase_rev_charge_"
                xmlids = candidates.get_external_id()
                candidates = candidates.filtered(
                    lambda tax: part in xmlids.get(tax.id, "")
                )
            tax = candidates if len(candidates) == 1 else taxes
        else:
            candidates = taxes.search([*domain, ("amount", "=", rate)]).filtered(
                lambda tax: not tax.has_negative_factor
            )
            # The fiscal position of the supplier tells which tax is meant.
            candidates = candidates & mapped_taxes or candidates
            if rate:
                excluded = candidates.filtered(lambda tax: not tax.price_include)
                tax = (excluded or candidates)[:1]
            elif len(candidates) > 1:
                if logs is not None:
                    logs.append(
                        self.env._(
                            "Multiple 0%% purchase taxes (%(category)s) on '%(line)s'. "
                            "Select a tax from: %(candidates)s.",
                            category=category or "-",
                            line=line_name,
                            candidates=", ".join(candidates.mapped("display_name")),
                        )
                    )
                return taxes
            else:
                tax = candidates
                xmlid = tax.get_external_id().get(tax.id, "")
                if (
                    logs is not None
                    and "_purchase_eu_" in xmlid
                    and tax not in mapped_taxes
                ):
                    logs.append(
                        self.env._(
                            "'%(tax)s' on '%(line)s' is a tax for intra-Community "
                            "acquisitions, but the XML states 0%% VAT (%(category)s). "
                            "Check the tax.",
                            tax=tax.display_name,
                            line=line_name,
                            category=category or "-",
                        )
                    )

        if not tax and logs is not None:
            logs.append(
                self.env._(
                    "No purchase tax for %(rate)s%% (%(category)s) on '%(line)s'.",
                    rate=rate,
                    category=category or "-",
                    line=line_name,
                )
            )
        return tax

    def _check_ebinterface_import_totals(self, invoice, tree, sign, logs):
        currency = invoice.currency_id
        gross = _number(_text(tree, "TotalGrossAmount"))
        payable = _number(_text(tree, "PayableAmount"))
        tax_amount = None
        tax_summary = _find(tree, "Tax")
        if tax_summary is not None:
            tax_amount = sum(
                self._get_ebinterface_import_tax_amount(item, currency)
                for item in [
                    *_findall(tax_summary, "TaxItem"),
                    *_findall(tax_summary, "OtherTax"),
                ]
            )
        untaxed = (
            gross - tax_amount if gross is not None and tax_amount is not None else None
        )
        for label, amount, odoo_amount in [
            (self.env._("Untaxed amount"), untaxed, invoice.amount_untaxed),
            (self.env._("Tax amount"), tax_amount, invoice.amount_tax),
            (self.env._("Gross amount"), gross, invoice.amount_total),
            (self.env._("Payable amount"), payable, invoice.amount_residual),
        ]:
            if amount is not None and currency.compare_amounts(
                sign * amount, odoo_amount
            ):
                logs.append(
                    self.env._(
                        "ebInterface totals differ for %(label)s "
                        "(XML: %(xml)s, Odoo: %(odoo)s).",
                        label=label,
                        xml=format_amount(self.env, sign * amount, currency),
                        odoo=format_amount(self.env, odoo_amount, currency),
                    )
                )

    def _get_ebinterface_import_tax_amount(self, item, currency):
        amount = _number(_text(item, "TaxAmount"))
        if amount is not None:
            return amount
        base = _number(_text(item, "TaxableAmount"), 0.0)
        rate = _number(_text(item, "TaxPercent"), 0.0)
        return currency.round(base * rate / 100)
