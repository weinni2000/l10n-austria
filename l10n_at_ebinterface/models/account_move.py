# Copyright 2026 ffriedolin
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from lxml import etree
from markupsafe import Markup

from odoo import Command, fields, models

from .account_edi_xml_ebinterface import INVOICE_TAGS, SCHEMA_URL


class AccountMove(models.Model):
    _inherit = "account.move"

    l10n_at_ebi_xml_file = fields.Binary(
        string="ebInterface XML File",
        attachment=True,
        copy=False,
    )
    l10n_at_ebi_xml_id = fields.Many2one(
        comodel_name="ir.attachment",
        string="ebInterface Attachment",
        compute="_compute_l10n_at_ebi_xml_id",
        depends=["l10n_at_ebi_xml_file"],
    )
    l10n_at_ebi_requires_review = fields.Boolean(
        string="ebInterface Import Requires Review",
        readonly=True,
        copy=False,
    )

    def _compute_l10n_at_ebi_xml_id(self):
        self._compute_linked_attachment_id("l10n_at_ebi_xml_id", "l10n_at_ebi_xml_file")

    def _get_fields_to_detach(self):
        return [*super()._get_fields_to_detach(), "l10n_at_ebi_xml_file"]

    def _l10n_at_ebi_set_review(self, review):
        # The journal calls _autopost_bill after the decoder's savepoint.
        values = {"l10n_at_ebi_requires_review": review}
        if review:
            values["auto_post"] = "no"
        self.write(values)

    def _autopost_bill(self):
        if self.l10n_at_ebi_requires_review:
            return
        return super()._autopost_bill()

    def _message_post_after_hook(self, new_message, message_values):
        if self.env.context.get("from_alias") and any(
            SCHEMA_URL.encode() in (attachment.raw or b"")
            for attachment in new_message.attachment_ids
        ):
            self = self.with_context(l10n_at_ebi_keep_messages=True)
        return super()._message_post_after_hook(new_message, message_values)

    def write(self, vals):
        if self.env.context.get("l10n_at_ebi_keep_messages") and "message_ids" in vals:
            # An email with several files creates several bills. After the import, Odoo
            # replaces the messages of the further bills with a copy of the email.
            # Link the import reports again.
            vals = {
                **vals,
                "message_ids": [
                    *vals["message_ids"],
                    *(Command.link(message.id) for message in self.message_ids),
                ],
            }
        return super().write(vals)

    def _extend_with_attachments(self, attachments, new=False):
        had_lines = bool(self.invoice_line_ids)
        result = super()._extend_with_attachments(attachments, new=new)
        if len(self) == 1 and self.is_purchase_document():
            # Odoo gives no reason, or does not say what to do.
            for attachment in attachments:
                if not result.get(attachment) and (
                    reason := self._get_l10n_at_ebi_skip_reason(attachment, had_lines)
                ):
                    self._l10n_at_ebi_report_skipped(attachment.name, reason)
        return result

    def _get_l10n_at_ebi_skip_reason(self, attachment, had_lines):
        """Tell why an ebInterface file was not imported, False for other files."""
        if SCHEMA_URL.encode() not in (attachment.raw or b""):
            return False
        files = attachment._unwrap_edi_attachments()
        if not files:
            return self.env._("The file is damaged. Ask the supplier for a new one.")
        if files[0]["type"] != "xml":
            return False
        tree = files[0]["xml_tree"]
        namespace = etree.QName(tree).namespace or ""
        if not namespace.startswith(SCHEMA_URL):
            return False
        if tree.tag not in INVOICE_TAGS:
            return self.env._(
                "ebInterface %s is not supported, only 6.0 and 6.1. Enter the bill by "
                "hand.",
                namespace.removeprefix(SCHEMA_URL).strip("/").replace("p", "."),
            )
        if had_lines:
            return self._get_l10n_at_ebi_type_reason(tree) or self.env._(
                "The bill already has lines. To import the file, delete all lines, "
                "save and upload the file again."
            )
        # The decoder reports the document type.
        return False

    def _get_l10n_at_ebi_type_reason(self, tree):
        document_type = tree.get("DocumentType")
        if document_type in ("Invoice", "CreditMemo"):
            return False
        labels = {
            "FinalSettlement": self.env._("final settlement"),
            "InvoiceForAdvancePayment": self.env._("advance payment invoice"),
            "InvoiceForPartialDelivery": self.env._("partial invoice"),
            "SelfBilling": self.env._("self-billing invoice"),
            "SubsequentCredit": self.env._("subsequent credit"),
            "SubsequentDebit": self.env._("subsequent debit"),
        }
        return self.env._(
            "The document type '%s' is not supported. Enter the bill by hand.",
            labels.get(document_type, document_type),
        )

    def _l10n_at_ebi_report_skipped(self, filename, reason):
        if not self.invoice_line_ids:
            self._l10n_at_ebi_set_review(True)
        self.message_post(
            body=Markup("<strong>%s</strong><br/>%s")
            % (
                self.env._("The ebInterface file '%s' was not imported.", filename),
                reason,
            ),
            subtype_xmlid="mail.mt_note",
        )

    def _get_edi_decoder(self, file_data, new=False):
        if file_data["type"] == "xml" and file_data["xml_tree"].tag in INVOICE_TAGS:
            return self.env["account.edi.xml.ebinterface"]._import_ebinterface_invoice
        return super()._get_edi_decoder(file_data, new=new)
