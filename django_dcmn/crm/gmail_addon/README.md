# DC Mobile Notary Gmail add-on

When a manager opens a customer email, the add-on finds the client in Zoho and shows the contact and, on request, the orders. A client with no contact for this email gets the orders at once, with the contact they are linked to; if there are none, a website chat lead. **Create invoice** (on an order) and **Invoice without an order** (under the list) open the invoice panel in a pop-up, where the manager signs in with an own DCMN login: the add-on itself can not send an invoice. **Add service…** opens the staff panel. **Create Zoho Order** makes a new lead for the client of the message: the manager picks the service, Django finds or creates the contact and puts the card where the web leads of that pipeline start (FBI goes to Apostille). One message makes one card per service, and an open card of the client is shown first. Booking from Gmail is not built yet (P3c).

It reads the sender, To, Reply-To and, for the comment of a new order, the subject of the open message, never its text, and has no compose scope. The client is the sender, unless that is one of our own addresses or a no-reply mailbox: then the one outside address in Reply-To or To. It calls `/api/billing/v1/gmail/context/` for the card, `/api/billing/v1/gmail/contact/` for a new Zoho contact after a confirm card and `/api/billing/v1/gmail/order/` for a new order. Django checks a Google ID token on every call and answers only the addresses in `CRM_GMAIL_ALLOWED_EMAILS`.

## Who owns what

- The company mail is Google Workspace (`dcmobilenotary.com`). The Apps Script project and its Google Cloud project belong to a **company Workspace account**, not to a personal one. Google lets only people of the owner's domain test the add-on, and only a company project can be published privately to the domain.
- Vlad (with a company account) is an Editor of the script. A tester must be an Editor too.
- Attach a **standard Google Cloud project** before anyone authorizes the script. Its OAuth client is the audience of the ID token (`CRM_GMAIL_OAUTH_CLIENT_ID`). Switching projects later changes it and makes everyone authorize again.

## Settings

| Variable | Service | Value |
|---|---|---|
| `CRM_GMAIL_ENABLED` | Django | `True` turns the Gmail endpoints on. Off: they answer 404. Only `1`, `true`, `yes`, `on` mean on. |
| `CRM_GMAIL_OAUTH_CLIENT_ID` | Django | The `aud` of the script's ID token, `….apps.googleusercontent.com`. |
| `CRM_GMAIL_ALLOWED_EMAILS` | Django | Bare primary addresses, comma-separated, no names (an alias does not match the token). Listing an address at a private domain makes that whole domain "our own": its mail is never taken for a client. |
| `INVOICES_GMAIL_ENABLED` | Django and Django Celery, same value | `True` adds the invoice buttons. Off: the sidebar still works and says to use Create Invoice in Zoho. Only the web reads it; releases before `feat/gmail-invoice-ready` also compare it between the two services, so keep them equal. |

Never change for the Gmail test:
- `CRM_ENGINE_TEST_ONLY` stays `False`. `True` would refuse the managers' Create buttons in Zoho on every real client.
- `INVOICES_TEST_ONLY` stays as it is. Before go-live (`True`) only ZZ TEST clients get invoice buttons and a new contact needs a ZZ TEST name and an address from `INVOICES_TEST_EMAILS`; after go-live it stays `False`.

`PII_HASH_SALT` and `BASE_DOMAIN=api.dcmobilenotary.net` are already set; with another domain the add-on hides every panel link.

## Set up the script

1. Company account, console.cloud.google.com: new project (for example "DCMN Gmail add-on"), no billing needed. OAuth consent screen: **Internal**, app name "DC Mobile Notary", support and developer emails. Give Vlad's company account Project Browser and OAuth Config Editor (or Editor). Note the project number.
2. Company account, script.google.com: new project "DC Mobile Notary Gmail". Share it as Editor with Vlad and the tester.
3. Project Settings: tick "Show appsscript.json manifest file in editor". Replace `appsscript.json` and `Code.gs` with the files of this folder at the commit that runs in production.
4. Project Settings → Google Cloud Platform (GCP) Project → Change project → the project number from step 1.
5. The client ID: add a temporary file with this function, run it once from the editor, authorize, read the Execution log, then delete the file. It logs the audience and the email, never the token.

   ```js
   function logClientId() {
     const part = ScriptApp.getIdentityToken().split('.')[1];
     const padded = part + '='.repeat((4 - part.length % 4) % 4);
     const claims = JSON.parse(Utilities.newBlob(Utilities.base64DecodeWebSafe(padded)).getDataAsString());
     Logger.log('aud=' + claims.aud + ' email=' + claims.email);
   }
   ```

## Test on production with one person

The sidebar shows every client of an open message to the people on the list, as Zoho does. **Add service…** is the live engine: press it only on ZZ TEST records. Open the sidebar on test messages only.

1. Test data: an external mailbox X (not `dcmobilenotary.com` / `.net`, not one of the staff addresses), listed in `INVOICES_TEST_EMAILS`. In Zoho a contact named ZZ TEST … with email X, and an order (for example Apostille Services) whose Client Name starts with ZZ TEST and whose email field (`Client_Email` or `Email`) is X: the sidebar finds orders by their email, not by the link. Link it to that contact or leave the link empty. A message from X in the tester's mailbox.
2. Railway, one call per service, then wait until both are green plus 2 minutes, then `python manage.py square_check`: no `config_split`.
   - Django: `CRM_GMAIL_ENABLED=True`, `CRM_GMAIL_OAUTH_CLIENT_ID=<aud>`, `CRM_GMAIL_ALLOWED_EMAILS=<tester>`, `INVOICES_GMAIL_ENABLED=True`.
   - Django Celery: `INVOICES_GMAIL_ENABLED=True`.
3. Tester, Apps Script editor: Deploy → Test deployments → Install. Reload Gmail, open the message from X, open DC Mobile Notary in the side panel, grant access.
4. Check: the contact; Create invoice and Show orders (both load the orders); Open in Zoho; Create invoice on the order and Invoice without an order open the panel in a pop-up that asks for the DCMN login and keeps it; Review is enough, send only the planned $1 test. Then an own reply to X, a no-reply sender, a message with Reply-To X, and the search by email and by Zoho link. A new contact only with Vlad's ok: it needs a second listed address Y that has no Zoho contact yet (add Y to `INVOICES_TEST_EMAILS` on both services in step 2, then `square_check`). Open a message from Y, Create Zoho contact with a ZZ TEST name, and delete that contact in Zoho after the test. Another Google account gets "does not have access".
5. Back: `CRM_GMAIL_ENABLED=False` on Django turns the sidebar off; `INVOICES_GMAIL_ENABLED=False` on both hides only the invoice buttons. Uninstall the test deployment.

| The sidebar says | Cause |
|---|---|
| "The Gmail integration is currently disabled." | `CRM_GMAIL_ENABLED` is off. |
| "Your Google account does not have access…" | 401: the token was refused (log `crm_gmail_auth_refused`: wrong `aud`, clock, certificates) or a setting is empty (no log line). 403: the address is not on the list. |
| "Too many DCMN requests in the last minute…" | More than 30 calls a minute from one person (or 120 from all Gmail users together). |
| "Invoices from Gmail are not switched on yet…" | `INVOICES_GMAIL_ENABLED` is off. |
| Nothing at all | Apps Script → Executions shows the error. |

If the metadata scope does not let the add-on read To or Reply-To, it uses the sender only, and an own reply shows the search.

## Roll out to the managers

A test deployment is for testers only: everyone on it must be an Editor and gets every saved change at once. For the managers:

1. Deploy → New deployment → gear → Add-on → Deploy. Copy the deployment ID (Manage deployments). Later updates: Manage deployments → Edit → New version; the ID stays.
2. Cloud project: enable Google Workspace Marketplace SDK. App Configuration: visibility **Private** (can not be changed later), Admin Only Install, Google Workspace add-on with the deployment ID, the five scopes of `appsscript.json`. Store listing (needed even when private): name, descriptions, icons 32×32 and 128×128, banner 220×140, a screenshot, Terms, Privacy and Support URLs. Publish: a private app needs no Google review.
3. Workspace super admin: Admin console → Apps → Google Workspace Marketplace apps → Install app → DC Mobile Notary → Admin install for the managers' group. It can take up to 24 hours.
4. Django: all managers' primary addresses in `CRM_GMAIL_ALLOWED_EMAILS`, both switches on. The list is the real gate: installing the add-on alone shows nothing.

## Local checks

From `django_dcmn/`:

```sh
node --test crm/tests/test_gmail_addon.mjs
DJANGO_SETTINGS_MODULE=django_dcmn.settings_test ../.venv/bin/python manage.py test crm.tests.test_gmail billing.tests.test_gmail
```
