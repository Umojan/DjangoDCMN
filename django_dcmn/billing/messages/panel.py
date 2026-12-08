"""Sentences of the panel (DESIGN §1; package C). The sentences about a Zoho record are in messages/zoho.py."""

from .zoho import MODULE_NOT_ALLOWED, NOT_FOUND, OFF, RETURN_REASON_SQUARE, RETURN_REASONS, TEST_ONLY, ZOHO_DOWN

# --- Codes of §1.9: (HTTP status, sentence) ---------------------------------------------------------
CODES: dict[str, tuple[int, str]] = {
    'off': (503, OFF),
    'paused': (200, 'New invoices are paused by {role}. Reason: {reason}. Payment updates still work.'),
    'module_not_allowed': (403, MODULE_NOT_ALLOWED),
    'test_only': (403, TEST_ONLY),
    'test_email': (400, 'Test mode: this email is not on the test list.'),
    'test_name': (400, 'Test mode: the client name must start with ZZ TEST.'),
    'test_profile': (400, 'Test mode: this Square profile is not a test profile. Create a new one.'),
    'not_found': (404, NOT_FOUND),
    'zoho_down': (503, ZOHO_DOWN),
    'square_down': (200, 'Square is not answering, so we cannot check for existing invoices. Sending is blocked. '
                         'Try again.'),
    'square_auth': (200, 'Square refused our access. Tell Vlad. Nothing was created.'),
    'not_configured': (200, 'Square is not connected yet. Existing invoices were not checked. Nothing can be sent.'),
    'location_bad': (400, 'This office cannot invoice in Square (inactive or not USD). Choose another office.'),
    'sign_in': (403, 'Sign in with your own DCMN login.'),
    'reauth': (403, 'Please sign in again to send. Your draft is saved.'),
    'not_in_group': (403, 'Your DCMN login may not use the invoice panel. Ask Vlad.'),
    'stale_draft': (409, 'This draft was changed in another window. Reload to see it.'),
    'in_flight': (409, '{who} is sending an invoice for this client now ({ref}). Wait for the result.'),
    'need_decision': (400, 'Decide about the invoices under "Please decide" first.'),
    'need_extra': (400, 'Confirm that this is an extra charge.'),
    'over_limit': (403, 'This is over your limit ({limit}). Ask {whom}.'),
    'due_past': (400, 'The due date has passed. Choose a new date.'),
    'no_recipient': (400, 'Add an email or a phone to bill this client.'),
    'other_client': (403, 'This record belongs to another client. Open it from Zoho.'),
    'rate': (429, 'Too many sends for this order in the last hour. Nothing was sent.'),
    'clicks': (429, 'Too many clicks in the last minute. Nothing was sent.'),
    'config_split': (503, 'The two servers have different settings. Tell Vlad. Nothing was sent.'),
    'crash': (500, 'DCMN hit an error. Nothing was duplicated. Try again; if it repeats, tell Vlad.'),
    # Not in §1.9: they follow from the same rules.
    'bad_request': (400, 'This page is out of date. Open the panel again.'),
    'draft_gone': (404, 'This draft is not here any more. Open the panel again to see the record.'),
    'invoice_gone': (404, 'This invoice was not found for this record.'),
    'managers_only': (403, 'Only managers can open this page.'),
    'price_changed': (400, 'A price changed. Check the items and send again.'),
    'scan_changed': (409, 'Something changed in Square since your review. Check the invoices and review again.'),
    'scan_running': (400, 'We are still looking in Square. Wait for the list, then press Review.'),
    'new_scan': (400, 'The email or phone changed, so we looked in Square again. Check the list, then press Review.'),
    'need_customer': (400, 'Choose the Square customer.'),
    'need_checked': (400, 'Tick "I checked the list" to create a new profile.'),
    'need_mail': (400, 'Choose where Square sends the invoice.'),
    'need_delivery': (400, 'Choose how the client gets the invoice.'),
    'bad_link': (400, 'This is not a link to a record of our Zoho. Copy it from the address bar of the record.'),
    'attach_refused': (409, 'This invoice counts on another record now. Reload to see it.'),
    'detach_refused': (409, 'This invoice can not be taken off this record. Reload to see it.'),
    'cancel_role': (403, 'A manager can cancel this.'),
    'cancel_refused': (409, 'This invoice can not be canceled here.'),
    'cancel_changed': (409, 'The invoice changed in Square. Nothing was canceled. This is how it is now.'),
    'cancel_reason': (400, 'Write the reason of the cancel (3 to 200 characters).'),
    'cancel_down': (200, 'Square is not answering. Nothing was canceled. Try again.'),
    'cancel_denied': (409, 'Square refused the cancel. Nothing was canceled. Check the status below.'),
    'cancel_failed': (200, 'Square did not confirm the cancel. Check the status below before you try again.'),
    'writes_off': (200, 'Dry run: nothing can be changed in Square now.'),
}
REAUTH_ACTION = 'Please sign in again to do this. Nothing was changed.'
REAUTH_CANCEL = 'Please sign in again to cancel. Nothing was canceled.'

# --- Problems of the form: pricing.Quote, drafts.save -----------------------------------------------
PROBLEMS = {
    'no_items': 'Add at least one item.',
    'too_many_lines': 'An invoice has at most 25 items.',
    'bad_kind': 'This item is not allowed. Remove it.',
    'bad_quantity': 'Quantity is a whole number from 1 to 99.',
    'bad_amount': 'Type an amount like 45.00.',
    'no_name': 'Say what the charge is for.',
    'price_gone': 'This price is no longer offered. Remove it and add another one.',
    'kind_closed': 'This kind of fee is closed in the price list.',
    'other_not_allowed': 'Only managers can add other charges.',
    'bad_discount': 'This discount can not be used here. Check its amount.',
    'discount_unused': 'This discount fits none of the items.',
    'total_low': 'The total must be at least $1.00.',
    'deposit_low': 'The deposit must be at least $1.00.',
    'bad_email': 'Check the email address.',
    'bad_title': 'Choose the title of the invoice.',
    'bad_plan': 'Choose full payment or a 50% deposit.',
    'due_missing': 'Choose the due date.',
    'due_past': 'The due date has passed. Choose a new date.',
    'due_far': 'The due date is more than 90 days away.',
    'due_order': 'The balance is due on or after the deposit.',
    'discount_reason': 'Write the reason of the discount.',
    'extra_reason': 'Write why this is an extra charge (3 to 200 characters).',
    'bad_delivery': 'Choose how the client gets the invoice.',
    'no_email': 'There is no email to send to.',
}

# --- Screen 1 ---------------------------------------------------------------------------------------
STARTED_AT = 'You started this at {time}.'
ZOHO_NOW = 'Zoho now has {value}.'
OTHER_DRAFT = '{who} also has a draft open ({time}).'
LOOKING = 'Looking in Square…'
STILL_LOOKING = 'Still looking. Square or our worker is slow.'
NO_INVOICES = 'No open or recent invoices for this client.'
NO_INVOICES_HERE = {'order': 'No invoices for this order.', 'quote': 'No invoices for this quote.',
                    'contact': 'No invoices without an order.'}
# The words of a record: what an invoice is put on, and where it stands.
RECORD_WORDS = {
    'order': {'bill': 'Order', 'here': 'This order', 'same': 'For this order', 'not': 'Not for this order',
              'none': 'None of these is for this order'},
    'contact': {'bill': 'Without an order', 'here': 'Without an order', 'same': 'For this client bill',
                'not': 'Not for it',
                'none': 'None of these is for this client bill'},
}
RECORD_WORDS['quote'] = RECORD_WORDS['order'] | {'bill': 'Quote'}
DECIDE = ('This client has these invoices. Is any of them for what you bill now? Your answer is stored for this '
          'record.')
DRAFT_CHIP = 'draft, not sent yet'
PENDING_CHIP = 'payment pending'
EXTRA_OPEN = 'An invoice is already open: {invoice}. Sending another one is an extra charge.'
EXTRA_PAID = 'This order already has a payment.'
EXTRA_PICKED = 'An invoice you put on this order is open or paid. Sending another one is an extra charge.'
PHONE_NOT_SENT = 'Phone not sent: not a valid US number.'
CUSTOMER_NEW = 'Not in Square yet. A customer profile will be created when you send.'
CUSTOMER_OVERFLOW = 'Too many profiles share this phone. They are not listed. Search by email.'
CUSTOMER_MAYBE = 'This profile in Square may be another person. Check it, then choose.'
CUSTOMER_OTHER = 'This Square profile is also used for another contact.'
NO_PRICES = ('No approved prices yet. The owner approves them in the price list. You can add fees or other charges '
             'inside the limits.')
NO_ORDER_PICKED = 'This client has {count} open {orders}. You are billing without an order.'
ORDERS_PARTIAL = 'Some records could not be loaded.'
RETURNED = 'Nothing was sent. {reason}'

# --- Review -----------------------------------------------------------------------------------------
NEW_PROFILE = 'New profile'
EMAIL_BLOCKS = {
    'no_email': 'There is no email on this invoice.',
    'test_email': CODES['test_email'][1],
    'not_in_square': 'The Square profile has no email.',
    'differs': 'Square would email {email}. Go back to change the customer or the email.',
}
WARN_EMAIL = 'Square emails the client. This cannot be undone.'
WARN_LINK = 'Square sends nothing. You send the link yourself.'
DRY_RUN_NOTE = 'Dry run: nothing is written to Square or Zoho. You see what would be sent.'
CANCEL_MANAGER = 'You can cancel an unpaid invoice later.'
CANCEL_AGENT = 'A manager can cancel an unpaid invoice later.'
CHECKING = 'Your check is older than 10 minutes. We are looking in Square again.'
CHANGED = {
    'new': 'New in Square: {invoice}.',
    'class': '{invoice} is {status} now.',
    'gone': '{invoice} is gone from Square.',
    'customers': 'The Square profiles of this client changed.',
    'payment': 'A payment appeared on this order.',
}

# --- Result -----------------------------------------------------------------------------------------
STEPS = ('Checking Square', 'Customer', 'Creating the invoice', 'Sending')
SENT_EMAIL = 'Sent by Square to {email}. Invoice {number}.'
SENT_LINK = 'Invoice {number} is ready.'
COPIED = 'Copied. Paste it into your email to the client.'
COPY_BY_HAND = 'The link is selected. Press Ctrl+C or Cmd+C to copy it.'
SENDING_NOW = '{who} is sending this now ({ref}). Wait for the result.'
STILL_WORKING = 'Still working. It is safe to close this window. The result will be a Note on the Zoho record.'
IN_CLEANUP = ('Nothing was sent. We are removing the draft from Square. You can edit the invoice in a moment.')
IN_UNKNOWN = ('Square did not answer in time. We are checking. Do not create another invoice. You will see a Note.')
DRY_RUN = 'Dry run: nothing was sent.'
ZOHO_LINES = {
    'clean': 'Zoho: saved',
    'dirty': 'Zoho: will be saved shortly',
    'retry': 'Zoho: will be saved shortly',
    'blocked': 'Zoho: not saved yet (Vlad has been told)',
    'stuck': 'Zoho: not saved yet (Vlad has been told)',
    'off': 'Zoho: not saved yet (Vlad has been told)',
}
ZOHO_CLOSED = 'Zoho copy is off'

# --- Cancel -----------------------------------------------------------------------------------------
CANCEL_EMAIL = 'Square emails the client that it is canceled.'
CANCEL_DEPOSIT = 'The deposit of {paid} is kept. To refund it, use Square.'
CANCEL_DRAFT = 'Your draft on {record}{total} will be replaced if you make a corrected one.'
CANCELED_CORRECT = 'The invoice was canceled. This is a new draft with the same items. Check it and review.'

OFFLINE = 'No connection. Nothing was sent by this click. We will check again when you are online.'


def return_reason(code: str) -> str:
    """What stands after "Nothing was sent." """
    return RETURN_REASONS.get(code, RETURN_REASON_SQUARE)
