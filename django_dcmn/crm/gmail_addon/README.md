# DC Mobile Notary Gmail add-on

When a manager opens a customer email, the add-on finds the client in Zoho and shows the contact and, on request, the orders. Add service opens the existing staff panel. Create invoice and Invoice without an order open the invoice panel, where the manager signs in with an own DCMN login: the add-on itself can not send an invoice. Book appointment requires Square access.

It reads the sender, To and Reply-To of the open message, never its text, and has no compose scope. The client is the sender, unless that is one of our own addresses or a no-reply mailbox: then the one outside Reply-To or To address. It calls one endpoint for context (`/api/billing/v1/gmail/context/`), which answers like the service engine while invoices are off, and `/api/billing/v1/gmail/contact/` for a new Zoho contact after a confirm card.

## Test deployment

1. In the approved Apps Script project, add `Code.gs` and `appsscript.json`. Use that project's OAuth client ID for `CRM_GMAIL_OAUTH_CLIENT_ID` in Django. Set `CRM_GMAIL_ALLOWED_EMAILS` to the test user's Google address.
2. Keep `CRM_ENGINE_TEST_ONLY=True`. Leave `INVOICES_TEST_ONLY` as it is: on before go-live, **off** after it (step N of the owner checklist; turning it on would stop the live invoices). Only `CRM_GMAIL_ALLOWED_EMAILS` limits the test. Set `CRM_GMAIL_ENABLED=True`, and `INVOICES_GMAIL_ENABLED=True` for the invoice links, only for the approved test window. Install the Apps Script test deployment on the listed user and grant its consent. Use a synthetic message whose sender matches a ZZ TEST Zoho record.
3. Verify the contact picker, Create invoice and Show orders (both load the orders), Zoho record links, Add service, Create invoice on an order, and Invoice without an order under the list. Verify an own reply, a no-reply sender, a message with Reply-To, and a new contact (live mode only; use a name that starts with ZZ TEST). The overlay must keep the panel login.
4. Turn `CRM_GMAIL_ENABLED` and `INVOICES_GMAIL_ENABLED` back off after the test. Workspace rollout needs the administrator's approval and the final list of manager accounts.

If the metadata scope does not let the add-on read To or Reply-To, it uses the sender only, and an own reply shows the search.

Local checks from the Django project directory:

```sh
node --test crm/tests/test_gmail_addon.mjs
DJANGO_SETTINGS_MODULE=django_dcmn.settings_test python3 manage.py test crm.tests.test_gmail billing.tests.test_gmail
```
