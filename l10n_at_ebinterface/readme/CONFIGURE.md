1. On the customer, select **ebInterface 6.1 (Austria)** as **eInvoice format**. The
   customer's **Reference** is exported as customer number.
2. Complete VAT number, address and email of the company, and a bank account with IBAN.
3. Put the legal wording for exempt and reverse-charge taxes in their **Legal Notes**.

Automatic matching of Austrian reverse-charge and intra-Community acquisition
taxes requires the original `l10n_at` tax template XML ID. If only copied or custom
taxes are configured for these imports, review the bills manually. The fiscal position
*Europäische Union* of the chart of accounts contains several acquisition taxes, the XML
does not tell which one applies: select it by hand on these bills. On export, the
template-specific ebInterface categories for Austrian 0% sales taxes also depend
on these XML IDs.

**e-Rechnung.gv.at (Austrian federal government)** has more rules, which the module does
not check. Use the test upload of e-Rechnung.gv.at first, but note:

- **Order reference:** required. Enter it in the **Customer Reference** of the invoice.
- **Supplier number:** required (`InvoiceRecipientsBillerID`), but this module does not
  export it. The test upload does not report that it is missing.
- **Order numbers with ten digits:** not supported yet. They require the position of the
  order on every invoice line, which this module does not export.
