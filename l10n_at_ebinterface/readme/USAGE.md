**Send:** post the invoice and use **Send & Print**.

**Import:** upload the XML in the vendor bills, drop it on a draft bill without lines or
send it to the email alias of the purchase journal. A draft bill with lines is never
overwritten: delete its lines first. If a file is not imported, the chatter states the
reason. Of several files in one message on a draft, only the first one is imported. After an import, the chatter lists everything that needs a check, for example an
unknown supplier, a new IBAN or different totals. Such bills show a warning and are not
posted automatically.

**New IBAN:** if the supplier already has a bank account, the bill keeps it. The new IBAN
is only reported, with every bill, until you confirm it and enter it at the supplier. An
IBAN entered there without *Send Money* does not replace an account that has it. If
the XML also states a stored account with *Send Money*, a note is enough: the bill uses
that account and can be posted automatically. If
the supplier has no bank account, the import stores the IBAN there, where it stays if the
bill is deleted, and reports only the first bill. So confirm it at the first bill, or
delete a wrong one at the supplier.

**Direct debit:** a note in the chatter states the collection date and the mandate. Bills
already paid, for example by card, get a note, too. Do not pay them by bank transfer.

If the base or the VAT of a rate differs from the XML by a few cents, a line *Rounding
difference (ebInterface)* is added and the VAT is set to the amount of the XML. Larger
differences are only reported. The payment term of the supplier takes precedence over
the due date of the XML.
