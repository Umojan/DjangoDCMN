"""Sentences of the Gmail answers (DESIGN §7; package E). The sidebar shows them as they are."""

OFF = 'Square invoices are switched off.'
GMAIL_OFF = 'Invoices from Gmail are not switched on yet. Use Create Invoice in Zoho.'
PAUSED = 'New invoices are paused: {reason}'
NO_REASON = 'no reason given'
TEST_ONLY = 'Test mode: only clients with a ZZ TEST name can be invoiced.'
DRY_RUN = 'Test mode: a Zoho contact can not be created now.'
TEST_NAME = 'Test mode: the name must start with ZZ TEST.'
TEST_EMAIL = 'Test mode: a new contact needs a test email address.'
TEST_CONTACT = 'Test mode: this email belongs to a contact that is not a ZZ TEST contact.'
CONTACTS_OFF = 'Invoices without an order are not enabled yet.'
NOT_CLIENT = 'This is not a client address.'
SEVERAL_CONTACTS = 'More than one contact has this email. Open the customer in Zoho.'
BAD_QUERY = 'Enter an email address or a Zoho record link.'
ZOHO_DOWN = 'Zoho did not answer. Try again in a minute.'
# The contact may have been created: the next try searches first.
ZOHO_DOWN_CREATING = 'Zoho did not answer in time. Try again in a minute. No second contact is created.'
