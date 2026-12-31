# Copyright 2026 Nikolaus Weingartmair
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from odoo import models

SIMULATED_VAT = "ATU12345675"
SIMULATED_SUPPLIER_NUMBER = "12345678"
SIMULATED_ORDER = "Z01:TEST"


class AccountEdiXmlEbinterface(models.AbstractModel):
    _inherit = "account.edi.xml.ebinterface"

    # The values are only filled for the export of a test run, see the context key.

    def _get_ebinterface_supplier_vat(self, invoice):
        vat = super()._get_ebinterface_supplier_vat(invoice)
        if not vat and invoice.env.context.get("l10n_at_ebi_simulate"):
            return SIMULATED_VAT
        return vat

    def _get_ebinterface_supplier_number(self, supplier, customer, invoice=None):
        number = super()._get_ebinterface_supplier_number(supplier, customer, invoice)
        if (
            not number
            and invoice is not None
            and invoice.env.context.get("l10n_at_ebi_simulate")
        ):
            return SIMULATED_SUPPLIER_NUMBER
        return number

    def _get_ebinterface_order_id(self, invoice):
        order = super()._get_ebinterface_order_id(invoice)
        if not (order or "").strip() and invoice.env.context.get(
            "l10n_at_ebi_simulate"
        ):
            return SIMULATED_ORDER
        return order
