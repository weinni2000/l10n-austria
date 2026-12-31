# Copyright 2026 Nikolaus Weingartmair
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

import random
from datetime import timedelta

from odoo import Command, api, fields, models
from odoo.exceptions import RedirectWarning, UserError

from .account_edi_xml_ebinterface import SIMULATED_ORDER

SALE = "account_tax_template_sales_"
VAT_20 = f"{SALE}20_code022"
VAT_13 = f"{SALE}13_code006"
VAT_10 = f"{SALE}10_code029"
UNITS = ("product_uom_hour", "product_uom_day", "product_uom_kgm", "product_uom_km")
FOREIGN_IBAN = "DE89370400440532013000"


class EbinterfaceTestScenario(models.AbstractModel):
    _name = "l10n_at.ebinterface.test.scenario"
    _description = "ebInterface Test Scenarios"

    @api.model
    def _get_scenarios(self):
        """Return (name, method) of each generated invoice."""
        _ = self.env._
        return [
            (_("One line with 20% VAT"), self._simple),
            (_("Several VAT rates and a note"), self._mixed_rates),
            (_("Discounts with odd percentages"), self._discounts),
            (_("Price with four decimals"), self._fine_price),
            (_("Price with five decimals"), self._finer_price),
            (_("Price with five decimals, odd quantity"), self._finest_price),
            (_("Price including VAT"), self._price_included),
            (_("Global VAT rounding"), self._global_rounding),
            (_("Cash rounding"), self._cash_rounding),
            (_("Negative line"), self._negative_line),
            (_("Negative quantity"), self._negative_quantity),
            (_("Line with quantity zero"), self._zero_quantity),
            (_("Zero invoice"), self._zero_invoice),
            (_("One hundred lines"), self._many_lines),
            (_("One thousand lines"), lambda: self._many_lines(1000)),
            (_("Special characters"), self._special_characters),
            (_("Emoji"), self._emoji),
            (_("Control character"), self._control_character),
            (_("Very long texts"), self._long_texts),
            (_("Long order reference"), self._long_reference),
            (_("Units of measure"), self._units),
            (_("Early payment discount"), self._early_payment),
            (_("Two installments"), self._installments),
            (_("Due in three years"), self._late_due_date),
            (_("Partly paid"), self._partly_paid),
            (_("Fully paid"), lambda: self._partly_paid(100)),
            (_("Foreign IBAN"), self._foreign_iban),
            (_("Swiss francs"), self._swiss_francs),
            (_("Reverse charge"), self._reverse_charge),
            (
                _("Reverse charge without VAT number"),
                lambda: self._reverse_charge(vat=False),
            ),
            (_("Delivery to Germany"), self._intra_community),
            (_("Export to Switzerland"), self._export_switzerland),
            (_("Exempt small business"), self._exempt),
            (_("Credit note"), self._credit_note),
            (_("Credit note balanced with its invoice"), self._credit_note_balanced),
            (_("Order number with ten digits"), self._order_number),
        ]

    @api.model
    def _generate(self, run):
        """Return the values of the test lines. All records are rolled back."""
        self = self.with_company(run.company_id).with_context(
            tracking_disable=True, no_vat_validation=True
        )
        scenarios = self._get_scenarios()
        generator = random.Random(run.seed)
        scenarios += [
            (
                self.env._("Random invoice %s", index + 1),
                lambda: self._random(generator),
            )
            for index in range(max(run.random_count, 0))
        ]
        lines = self.env["l10n_at.ebinterface.test.line"]
        result = []
        for index, (name, method) in enumerate(scenarios, start=1):
            values = {}
            try:
                with lines._rolled_back():
                    values = lines._get_export_values(
                        method(), run, number=f"SIM-{run.seed}-{index:03}"
                    )
            except (RedirectWarning, UserError) as error:
                # The first argument of a RedirectWarning is its message.
                values = {"state": "export_error", "message": error.args[0]}
            result.append({"name": name, **values})
        return result

    # Helpers

    def _tax(self, xmlid):
        chart = self.env["account.chart.template"]
        tax = chart.ref(xmlid, raise_if_not_found=False)
        if not tax:
            raise UserError(
                self.env._("The company has no tax '%s' of the Austrian chart.", xmlid)
            )
        return tax

    def _customer(self, country="base.at", vat="ATU23456784", **values):
        return self.env["res.partner"].create(
            {
                "name": "Testkunde Wolkenwerk",
                "is_company": True,
                "street": "Mustergasse 20",
                "zip": "1010",
                "city": "Testort",
                "country_id": self.env.ref(country).id,
                "email": "kunde@example.com",
                "vat": vat,
                **values,
            }
        )

    def _line(self, price, tax=VAT_20, **values):
        tax = self._tax(tax) if isinstance(tax, str) else tax
        return Command.create(
            {
                "name": "Testleistung",
                "price_unit": price,
                "tax_ids": [Command.set(tax.ids)],
                **values,
            }
        )

    def _invoice(self, lines, customer=None, **values):
        customer = customer or self._customer()
        invoice = self.env["account.move"].create(
            {
                "move_type": "out_invoice",
                "partner_id": customer.id,
                "invoice_date": fields.Date.context_today(self),
                "ref": SIMULATED_ORDER,
                "invoice_line_ids": lines,
                **values,
            }
        )
        invoice.action_post()
        return invoice

    # Scenarios

    def _simple(self):
        return self._invoice([self._line(100)])

    def _mixed_rates(self):
        note = {"display_type": "line_note", "name": "Testnotiz"}
        return self._invoice(
            [
                self._line(100),
                Command.create(note),
                self._line(49.9, VAT_10, quantity=3),
                self._line(12.35, VAT_13, quantity=7),
            ]
        )

    def _discounts(self):
        return self._invoice(
            [
                self._line(99.99, quantity=3, discount=33.33),
                self._line(1234.56, discount=7.5),
                self._line(20, discount=100),
            ]
        )

    def _fine_price(self):
        return self._invoice([self._line(0.1234, quantity=1234.5678)])

    def _finer_price(self):
        return self._invoice([self._line(0.12345, quantity=1000)])

    def _finest_price(self):
        return self._invoice([self._line(0.12345, quantity=1234.5678)])

    def _included_tax(self, xmlid):
        return self._tax(xmlid).copy(
            {"name": f"Test {xmlid}", "price_include_override": "tax_included"}
        )

    def _price_included(self):
        return self._invoice([self._line(10, self._included_tax(VAT_20))])

    def _round_globally(self):
        self.env.company.sudo().tax_calculation_rounding_method = "round_globally"

    def _global_rounding(self):
        self._round_globally()
        return self._invoice(
            [self._line(1.111 * index, quantity=1.5) for index in range(1, 16)]
        )

    def _cash_rounding(self):
        account = self.env["account.account"].search(
            [
                *self.env["account.account"]._check_company_domain(self.env.company),
                ("account_type", "=", "income"),
            ],
            limit=1,
        )
        rounding = self.env["account.cash.rounding"].create(
            {
                "name": "Test 0.05",
                "rounding": 0.05,
                "rounding_method": "HALF-UP",
                "strategy": "add_invoice_line",
                "profit_account_id": account.id,
                "loss_account_id": account.id,
            }
        )
        return self._invoice([self._line(100.02)], invoice_cash_rounding_id=rounding.id)

    def _negative_quantity(self):
        return self._invoice(
            [self._line(100, quantity=5), self._line(100, quantity=-2)]
        )

    def _zero_quantity(self):
        return self._invoice([self._line(100), self._line(50, quantity=0)])

    def _zero_invoice(self):
        return self._invoice([self._line(0)])

    def _negative_line(self):
        return self._invoice([self._line(1000), self._line(-300, name="Anzahlung")])

    def _many_lines(self, count=100):
        return self._invoice(
            [
                self._line(index + 0.99, name=f"Testposten {index}", quantity=index)
                for index in range(1, count + 1)
            ]
        )

    def _special_characters(self):
        name = "Prüfung <Ä&Ö> „50 %“ € – ½ \"x\" 'y'\nZweite Zeile " + "lang " * 100
        customer = self._customer(name="Müller & Söhne <Test> GmbH")
        return self._invoice([self._line(10, name=name)], customer)

    def _emoji(self):
        return self._invoice([self._line(10, name="Test 🚀 𝄞 漢字 العربية")])

    def _control_character(self):
        # Word uses this character for line breaks in copied texts.
        return self._invoice([self._line(10, name="Zeile 1\x0bZeile 2")])

    def _long_texts(self):
        customer = self._customer(name="Lange Firma " * 30, street="Langgasse " * 30)
        lines = [self._line(10, name="Sehr langer Text. " * 600)]
        return self._invoice(lines, customer)

    def _long_reference(self):
        return self._invoice([self._line(100)], ref="Z01:" + "A" * 60)

    def _units(self):
        category = self.env["uom.category"].create({"name": "Test"})
        custom = self.env["uom.uom"].create(
            {
                "name": "Pauschale/Monat",
                "category_id": category.id,
                "uom_type": "reference",
            }
        )
        units = [self.env.ref(f"uom.{xmlid}") for xmlid in UNITS] + [custom]
        return self._invoice(
            [self._line(12.5, quantity=1.25, product_uom_id=unit.id) for unit in units]
        )

    def _early_payment_term(self):
        return self.env["account.payment.term"].create(
            {
                "name": "Test 2% Skonto",
                "early_discount": True,
                "discount_days": 10,
                "discount_percentage": 2,
                "early_pay_discount_computation": "included",
                "line_ids": [
                    Command.create(
                        {"value": "percent", "value_amount": 100, "nb_days": 30}
                    )
                ],
            }
        )

    def _early_payment(self):
        term = self._early_payment_term()
        return self._invoice([self._line(100)], invoice_payment_term_id=term.id)

    def _installments(self):
        part = {"value": "percent", "value_amount": 50}
        term = self.env["account.payment.term"].create(
            {
                "name": "Test 50/50",
                "line_ids": [
                    Command.create({**part, "nb_days": 0}),
                    Command.create({**part, "nb_days": 30}),
                ],
            }
        )
        return self._invoice([self._line(100)], invoice_payment_term_id=term.id)

    def _late_due_date(self):
        due = fields.Date.context_today(self) + timedelta(days=1095)
        return self._invoice(
            [self._line(100)], invoice_payment_term_id=False, invoice_date_due=due
        )

    def _foreign_iban(self):
        partner = self.env.company.partner_id
        banks = self.env["res.partner.bank"].sudo().with_context(active_test=False)
        bank = banks.search(
            [
                ("partner_id", "=", partner.id),
                ("sanitized_acc_number", "=", FOREIGN_IBAN),
            ],
            limit=1,
        ) or banks.create({"partner_id": partner.id, "acc_number": FOREIGN_IBAN})
        invoice = self._invoice([self._line(100)])
        # Set it later: Odoo does not post invoices with an untrusted account.
        invoice.partner_bank_id = bank
        return invoice

    def _swiss_francs(self):
        currency = self.env.ref("base.CHF").sudo()
        currency.active = True
        today = fields.Date.context_today(self)
        rates = currency.rate_ids.filtered(
            lambda rate: rate.name == today and rate.company_id == self.env.company
        )
        if not rates:
            self.env["res.currency.rate"].sudo().create(
                {
                    "currency_id": currency.id,
                    "name": today,
                    "company_id": self.env.company.root_id.id,
                    "rate": 0.95,
                }
            )
        return self._invoice([self._line(100)], currency_id=currency.id)

    def _partly_paid(self, paid=25):
        invoice = self._invoice([self._line(100)])
        # A credit note needs no payment method or bank journal.
        credit = self._invoice([self._line(paid)], invoice.partner_id, **self._refund())
        (invoice | credit).line_ids.filtered(
            lambda line: line.account_type == "asset_receivable"
        ).reconcile()
        return invoice

    def _refund(self):
        return {"move_type": "out_refund"}

    def _reverse_charge(self, vat="ATU23456784"):
        lines = [self._line(500, f"{SALE}rev_charge_0_code021")]
        return self._invoice(lines, self._customer(vat=vat))

    def _intra_community(self):
        customer = self._customer("base.de", "DE123456788")
        return self._invoice([self._line(500, f"{SALE}eu_0_code017")], customer)

    def _export_switzerland(self):
        customer = self._customer("base.ch", False)
        return self._invoice([self._line(500, f"{SALE}non_eu_0_code011")], customer)

    def _exempt(self):
        return self._invoice([self._line(80, f"{SALE}0_code016")])

    def _credit_note(self):
        return self._invoice([self._line(40)], **self._refund())

    def _credit_note_balanced(self):
        original = self._invoice([self._line(100)])
        return self._invoice(
            [self._line(40)],
            original.partner_id,
            reversed_entry_id=original.id,
            **self._refund(),
        )

    def _order_number(self):
        return self._invoice([self._line(100)], ref="4700000000")

    def _random(self, generator):
        """Combine the features that are accepted on their own at random."""
        taxes = {xmlid: self._tax(xmlid) for xmlid in (VAT_20, VAT_13, VAT_10)}
        if generator.random() < 0.2:
            taxes = {xmlid: self._included_tax(xmlid) for xmlid in taxes}
        if generator.random() < 0.4:
            self._round_globally()
        values = {}
        if generator.random() < 0.2:
            values = self._refund()
        elif generator.random() < 0.3:
            values["invoice_payment_term_id"] = self._early_payment_term().id
        lines = []
        for index in range(generator.randint(1, 15)):
            price = generator.uniform(0.01, 2000)
            lines.append(
                self._line(
                    round(price, generator.choice((2, 2, 2, 3, 4))),
                    taxes[generator.choice((VAT_20, VAT_20, VAT_13, VAT_10))],
                    name=f"Testposten {index + 1}",
                    quantity=round(generator.uniform(0.1, 50), generator.choice((0, 2)))
                    or 1,
                    discount=generator.choice((0, 0, 5, 12.5, 33.33)),
                    product_uom_id=self.env.ref(f"uom.{generator.choice(UNITS)}").id,
                )
            )
        if len(lines) > 3 and generator.random() < 0.3:
            # Deduct a down payment.
            price = -round(generator.uniform(0.01, 1), 2)
            lines.append(self._line(price, taxes[VAT_20], name="Anzahlung"))
        return self._invoice(lines, **values)
