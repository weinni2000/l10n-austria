1. Open *Accounting > Customers > ebInterface Test Upload* and create a test run.
2. **Load Invoices** exports all posted customer invoices and credit notes, optionally
   of a period. **Generate Test Invoices** exports typical and random invoices. They are
   rolled back at once and leave no entries or number gaps.
3. **Upload for Test** sends the XML files in the background, one every ten seconds.

**Expected** is the result by the rules that are known, checked in Odoo before the
upload. Bold lines had another result: look at them first.

**Check Import** reads each XML as a vendor bill, compares totals, VAT and lines with
the XML and undoes the import. It needs no upload.

**Fill Missing Data** adds for example the order reference and the supplier number to
the XML only. The list shows what is missing: a real upload needs it.

**Anonymize** is active by default. Dates, amounts, countries and units stay. Without
it, data of your customers is sent to a server of the Federal Ministry of Finance.

**Ignore Payments** exports loaded invoices with their full amount. The portal rejects
invoices that are already paid, also partly.

The result only covers the rules for public authorities. An invoice to a company can be
rejected here and still be correct.
