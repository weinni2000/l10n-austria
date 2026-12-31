# Copyright 2026 Nikolaus Weingartmair
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from odoo import Command, api, fields, models
from odoo.exceptions import UserError


class EbinterfaceTestRun(models.Model):
    _name = "l10n_at.ebinterface.test.run"
    _description = "ebInterface Test Run"
    _order = "id desc"

    name = fields.Char(
        required=True,
        default=lambda self: self.env._(
            "Test of %s", fields.Date.context_today(self).isoformat()
        ),
    )
    company_id = fields.Many2one(
        comodel_name="res.company",
        required=True,
        default=lambda self: self.env.company,
    )
    date_from = fields.Date(string="Invoices From")
    date_to = fields.Date(string="Invoices To")
    simulate = fields.Boolean(
        string="Fill Missing Data",
        default=True,
        help="Fill the order reference, supplier number, VAT number, addresses, email "
        "and bank account in the exported XML if they are missing. Records are not "
        "changed.",
    )
    anonymize = fields.Boolean(
        default=True,
        help="Replace names, addresses, VAT and bank account numbers, references and "
        "descriptions in the XML. Dates, amounts, countries and units stay.",
    )
    ignore_payments = fields.Boolean(
        default=True,
        help="Export loaded invoices with their full amount, as before any payment. "
        "The test system rejects invoices that are already paid, also partly.",
    )
    random_count = fields.Integer(string="Random Invoices", default=10)
    seed = fields.Integer(
        default=1, help="The same number generates the same random invoices."
    )
    line_ids = fields.One2many(
        comodel_name="l10n_at.ebinterface.test.line", inverse_name="run_id"
    )
    total_count = fields.Integer(compute="_compute_counts")
    accepted_count = fields.Integer(compute="_compute_counts")
    rejected_count = fields.Integer(compute="_compute_counts")
    failed_count = fields.Integer(compute="_compute_counts")
    queued_count = fields.Integer(compute="_compute_counts")

    @api.depends("line_ids.state")
    def _compute_counts(self):
        for run in self:
            states = run.line_ids.mapped("state")
            run.total_count = len(states)
            run.accepted_count = states.count("accepted")
            run.rejected_count = states.count("rejected")
            run.failed_count = states.count("export_error") + states.count("error")
            run.queued_count = states.count("queued")

    def action_load_invoices(self):
        """Add all posted customer invoices and credit notes, and export them."""
        self.ensure_one()
        domain = [
            ("company_id", "=", self.company_id.id),
            ("move_type", "in", ("out_invoice", "out_refund")),
            ("state", "=", "posted"),
            ("id", "not in", self.line_ids.move_id.ids),
        ]
        if self.date_from:
            domain.append(("invoice_date", ">=", self.date_from))
        if self.date_to:
            domain.append(("invoice_date", "<=", self.date_to))
        moves = self.env["account.move"].search(domain, order="invoice_date, id")
        if not moves:
            raise UserError(self.env._("There are no further posted invoices."))
        lines = self.env["l10n_at.ebinterface.test.line"].create(
            [
                {"run_id": self.id, "name": move.name, "move_id": move.id}
                for move in moves
            ]
        )
        lines._export()

    def action_generate(self):
        """Export generated invoices. The invoices themselves are not kept."""
        self.ensure_one()
        self.line_ids.filtered(lambda line: not line.move_id).unlink()
        scenarios = self.env["l10n_at.ebinterface.test.scenario"]
        self.line_ids = [Command.create(values) for values in scenarios._generate(self)]

    def action_export(self):
        """Export the invoices again, for example after a change of the options."""
        self.ensure_one()
        self.line_ids.filtered("move_id")._export()
        if any(not line.move_id for line in self.line_ids):
            self.action_generate()

    def action_upload(self):
        self.ensure_one()
        lines = self.line_ids.filtered(lambda line: line.state in ("ready", "error"))
        lines = lines.filtered("xml_file")
        if not lines:
            raise UserError(self.env._("There is no exported XML to upload."))
        lines.write({"state": "queued", "message": False})
        self.env.ref("l10n_at_ebinterface_test_upload.ir_cron_upload").sudo()._trigger()

    def action_reimport(self):
        """Import every XML as vendor bill and compare it. Nothing is kept."""
        self.line_ids._check_reimport()

    def action_cancel_upload(self):
        self.line_ids.filtered(lambda line: line.state == "queued").state = "ready"
