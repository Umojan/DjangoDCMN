"""Sentences about a Zoho record and of the Zoho notes (DESIGN §1.9, §2.4, §5.6; package D)."""

OFF = 'Square invoices are switched off. Nothing was created.'
MODULE_NOT_ALLOWED = 'Invoices are not enabled for this module yet.'
TEST_ONLY = 'Test mode: only records with a ZZ TEST client name can be invoiced.'
NOT_FOUND = 'This record was not found in Zoho.'
ZOHO_DOWN = 'Zoho is not answering. Try again in a minute. Nothing was created.'

# Payment data of the record, shown in the panel.
ZOHO_SAYS = 'Zoho says: {value}'
ZOHO_AMOUNT_PAID = 'Zoho says: amount paid {amount}'
PAID_ON_WEBSITE = 'Paid on the website'

# Notes. A Zoho status word is its own title.
NOTE_TITLES = {
    'sent': 'Sent', 'returned': 'Not sent', 'extra': 'Extra charge confirmed', 'attached': 'Attached',
    'detached': 'Detached',
}
NOTE_LEADS = {
    'sent_email': 'Square emailed the invoice.',
    'sent_link': 'The invoice is ready. Square sent no email.',
    'returned': 'Nothing was sent.',
    'extra': 'Confirmed as an extra charge: {reason}',
    'attached': 'This invoice counts on this record now.',
    'detached': 'This invoice does not count on this record any more.',
}
NOTE_MONEY = '{paid} paid of {total}.'
NOTE_BALANCE = 'Balance {balance} due {due}.'
NOTE_NEXT = '{now} due {due}, balance {balance} due {later}.'
NOTE_BALANCE_NO_DATE = 'Balance {balance}.'

# return_code of §2.4 → what stands after "Nothing was sent."
RETURN_REASONS = {
    'mode_changed': 'The settings changed.',
    'paused': 'New invoices were paused.',
    'test_only': 'Only ZZ TEST records can be invoiced now.',
    'source_changed': 'The Zoho record changed.',
    'payment_seen': 'A payment appeared on this order.',
    'scan_changed': 'A new or changed invoice was found for this client.',
    'due_past': 'The due date has passed.',
    'price_changed': 'A price changed.',
    'location_bad': 'This office cannot invoice now.',
    'customer_gone': 'The Square profile was merged, deleted or changed.',
    'customer_changed': 'The Square profile changed, or another one with this email or phone was just made.',
    'recipient_changed': 'Square would email another address.',
    'draft_changed': 'The draft was changed in Square.',
    'total_mismatch': 'Square calculated another total.',
    'gave_up': 'Square did not answer for 30 minutes.',
}
RETURN_REASON_SQUARE = 'Square refused the invoice.'
