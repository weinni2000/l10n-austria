# Copyright 2026 Nikolaus Weingartmair
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

{
    "name": "Austria - ebInterface Test Upload",
    "summary": "Check invoices with the test upload of e-Rechnung.gv.at",
    "version": "18.0.1.0.0",
    "category": "Accounting/Localizations/EDI",
    "author": "Nikolaus Weingartmair, Odoo Community Association (OCA)",
    "website": "https://github.com/OCA/l10n-austria",
    "license": "AGPL-3",
    "depends": ["l10n_at_ebinterface"],
    "data": [
        "security/ir.model.access.csv",
        "security/ebinterface_test_security.xml",
        "data/ir_cron.xml",
        "views/ebinterface_test_views.xml",
    ],
    "installable": True,
}
