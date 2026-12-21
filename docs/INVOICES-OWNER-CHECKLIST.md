# Square invoices: what to do when access arrives

One step after another, A to N. Each step says who does it, what to do, how to check, and how to go back. Do not start a step before the check of the step before is green. Where a check may still be red, the step says so.

**Owner** = the owner of the Square account. **Vlad** = the developer. Menu names in Square may differ a little.

## Rules

1. **A token or a key is never sent by chat or email, and never written in a file.** The owner copies it in Square and pastes it into Railway. This document has only the names.
2. Each setting goes into **both** Railway services: `Django` and `Django Celery`. The values must be the same. If they differ, nothing can be sent (`The two servers have different settings`).
3. After a change Railway restarts both services. Wait until both are green, then 2 more minutes.
4. Commands run in the shell of the Django service: `railway ssh --service Django`.
5. Our team never types a card number and never makes a refund.

## The settings

| Name | What to put |
|---|---|
| `INVOICES_ENABLED` | `True` or `False`. The main switch. Empty means off |
| `INVOICES_MODE` | `dry_run` or `live`. Empty means `dry_run` |
| `INVOICES_TEST_ONLY` | `True` or `False`. Empty means on |
| `INVOICES_TEST_EMAILS` | own test mailboxes, with commas. In test only no other email can be on an invoice, also not on one by link |
| `INVOICES_SOURCES_ALLOWED` | Zoho modules that may invoice. Empty means all ten |
| `INVOICES_ZOHO_WRITEBACK` | leave empty (on). `False` stops all writes to Zoho |
| `INVOICES_GMAIL_ENABLED` | `True` in step N, the same on both services |
| `CRM_GMAIL_ENABLED`, `CRM_GMAIL_OAUTH_CLIENT_ID`, `CRM_GMAIL_ALLOWED_EMAILS` | step N, on `Django` only. See `django_dcmn/crm/gmail_addon/README.md` |
| `INVOICES_EMIT_SIGNALS` | leave empty (off) |
| `INVOICES_NOTIFY_EMAILS` | who gets the alerts and the daily summary. Empty means the present alert list |
| `SQUARE_ENVIRONMENT` | `sandbox` or `production` |
| `SQUARE_ACCESS_TOKEN` | **secret, the owner sets it** |
| `SQUARE_LOCATION_IDS` | office ids, with commas. The first one is the default |
| `SQUARE_WEBHOOK_URL` | `https://api.dcmobilenotary.net/api/square/webhook/` |
| `SQUARE_WEBHOOK_SIGNATURE_KEY` | **secret, the owner sets it** |

`PII_HASH_SALT` is already set for the quote form. It must be there on both services, the same, 32 characters or more. Never change it later.

`QUOTES_CLIENT_IP_HEADER` stays empty (`x-real-ip`): see step A.

## How to stop

| How | What it stops | How fast |
|---|---|---|
| `/admin/` → Square invoices → **Billing — Control** → tick `paused`, write the reason | new invoices, also one that is being sent: it is read before each step in Square. Cancel, payments and Zoho go on | at once |
| `INVOICES_MODE=dry_run` | everything that writes to Square or Zoho, also cancel. Payments are still recorded here | one restart |
| `INVOICES_ENABLED=False` | the panel and the buttons. Events of Square are stored and applied later | one restart |
| `INVOICES_ZOHO_WRITEBACK=False` | only the writes to Zoho | one restart |
| Square Developer Console → our app → revoke the token | everything: nothing can reach Square | at once |

In an incident: pause first, then cancel the wrong invoices in the panel or in Square. Use the other switches after that. Cancel in the panel also works with test only on and for a module that is not in the list.

## What only the owner can give

1. Square: one app with a sandbox token, a production token and the webhook keys. Which offices may invoice.
2. The price list: prices, fees with their limits, discounts with their caps, confirmed in writing.
3. The names and emails of everybody who may invoice, and who of them is a manager. Each person gets an own DCMN login.
4. **What fills Leads ("Square to Zoho CRM") from Square today, in which direction, and what it starts.** Step M waits for this answer.
5. A yes for the $1 check in step J. If wanted, the owner's own payment and refund of $1.
6. A yes or other numbers for our limits: agent $5,000 an invoice and $1,500 a typed charge; manager $25,000 and $10,000; due in 7 days (full), 3 days (deposit), 14 days (balance); agents may type other charges.
7. The office phone and email for the page that a client sees when an old link is closed.
8. Google Workspace: an administrator and the list of mailboxes for the Gmail add-on.

---

## A. Code in production, everything off

1. Vlad, before the deploy: nothing to set. The address of a caller is now Railway's `X-Real-IP` (`QUOTES_CLIENT_IP_HEADER`, empty means `x-real-ip`). It was the right-most `X-Forwarded-For` entry, and on 2026-12-01 that entry held addresses the callers had sent (`198.51.x.x`, a documentation range). The same address feeds the quote throttles (live today), the CRM log, the login limit and the panel audit. The login limit is live from this step on, also with invoices off: 10 wrong passwords in 10 minutes for one name from one address, and 50 for one name or from one address. If all people shared one address, 50 wrong passwords from anywhere would close the login for everybody for 10 minutes: point 3 checks it.
2. Vlad, with the owner's OK: deploy, run `migrate`. No invoice setting is set yet.
3. Check: the admin login works. Then two checks of the address, with made-up names that nobody has. Each counter ends by itself after 10 minutes.
   - Forged headers. From the office: `python3 scripts/check_client_ip.py https://api.dcmobilenotary.net`. It must end with `PASS`. Run it at most twice in 10 minutes. `FAIL` means the server takes an address the caller sent: go back (below) and stop here. `QUOTES_CLIENT_IP_HEADER=x-forwarded-for` on both services only brings back the old rule, which has the same hole.
   - Different people, different addresses. From a phone on the mobile network (Wi-Fi off) enter 10 wrong passwords for a made-up name, and once more. The phone must say `Too many failed logins. Try again in 10 minutes.` Now enter the same made-up name from the office: it must show the **normal** login error. If the office is refused too, everybody has one address: go back (below) and stop here.
4. Check: `square_check` starts and shows `flags off`; `https://api.dcmobilenotary.net/billing/panel/` says `Square invoices are switched off. Nothing was created.`

Back: deploy the version before. The new tables can stay. From then on make a user **inactive** and do not delete one (and do not delete a quote that was billed): the old version does not know the links of the new tables and the delete answers 500. If the old version is to stay for good and no invoice was made: run `migrate billing zero` while the new version is still deployed, then go back.

## B. Zoho fields, views and buttons

1. Vlad, with the owner's OK: `ZOHO-INVOICES-SETUP.md`, Z1 to Z7.
2. Check: `zoho_schema --verify` has nothing to add. `square_check` says `The 81 Square fields are known`. If `refresh_zoho_schema` printed `skipped` (all Zoho background work is off), the line `zoho fields` stays `FAIL` until step F; that is allowed here and in E. The timeline of one ZZ TEST record per module shows that no rule ran. Each button opens the right address.

Back: mark the fields as unused, hide the buttons.

## C. Sandbox token

1. Owner: open `https://developer.squareup.com/apps` and sign in with the owner's Square account. Create one application: `DCMN Invoices`.
2. Owner: open the application, choose **Sandbox** (the switch at the top), open **Credentials**, show the **Access token**.
3. Owner: Railway → service `Django` → Variables: add `SQUARE_ACCESS_TOKEN` with this value. The same in `Django Celery`.
4. Vlad: `SQUARE_ENVIRONMENT=sandbox` on both.
5. Check: `python3 manage.py square_check` shows `PASS token accepted` and `PASS environment`.

Back: delete the two variables.

## D. Offices and webhook

1. Vlad: `python3 manage.py square_check --locations`. Put the id of the sandbox office into `SQUARE_LOCATION_IDS`. Put the address of the table above into `SQUARE_WEBHOOK_URL`.
2. Vlad: `python3 manage.py square_setup` (it only shows the plan), then `python3 manage.py square_setup --apply --confirm sandbox`.
3. Check: it says `Subscription ... is ready`.

Back: `square_setup --disable --confirm sandbox`.

## E. Webhook key

1. Owner: Developer Console → `DCMN Invoices` → Sandbox → **Webhooks** → **Subscriptions** → `DCMN invoices` → show the **Signature key**.
2. Owner: put it into `SQUARE_WEBHOOK_SIGNATURE_KEY` on both services.
3. Vlad: `python3 manage.py square_check --webhook-test`.
4. Check: no line starts with `FAIL`, except `zoho fields` if step B allowed it. Two `WARN` are normal: `plan` (Square does not let us check it) and `prices` (until step L).

Back: delete the variable. Square's events are then refused and come again later.

## F. First invoices in the sandbox

1. Vlad: in `/admin/` make one login per tester (staff, own password) and put it into the group `billing_panel` or `billing_manager`. Make the owner's own login too, in the group `billing_owner`: without it nobody can approve a price in point 5.
2. Vlad: `INVOICES_ENABLED=True`, `INVOICES_MODE=live`, `INVOICES_TEST_ONLY=True`, `INVOICES_TEST_EMAILS` = own test mailbox.
3. Vlad: if `zoho fields` was red: run the command of Z2.4 of the Zoho setup again. `square_check` now has no `FAIL` at all.
4. Vlad: all nine buttons show the right client in the panel (part 2 of Z7 of the Zoho setup).
5. Vlad: load the price list as a draft (the two commands of step L1). The owner approves, for this test only, one service price and one discount for it (how: L3 and L4). Nobody else can send now: test only is on.
6. Vlad: script M1 on ZZ TEST records. Write down the answer of each line:
   - deposit invoice, pay the deposit with the Square test card, pay the balance;
   - partial refund, full refund; cancel, then refund of a deposit (by a sandbox script that is not part of the app);
   - an invoice and a draft made by hand in the sandbox dashboard are found;
   - the webhook of our own account arrives;
   - due today works, due in the past is refused; a total with an odd cent and a deposit;
   - when the public link appears; the invoice version between create and send; email in capital letters is found; a fixed discount on one line; two customer profiles merged.
7. Check: after each event the Zoho record shows the right status, paid and balance, and one Note.
8. Owner: take the two test approvals back (untick **Approved**).

Back: `INVOICES_ENABLED=False`, the two test approvals taken back.

## G. End of the sandbox

1. Vlad: `INVOICES_MODE=dry_run`.
2. Vlad: `python3 manage.py square_setup --disable --confirm sandbox`. Two subscriptions with one address break the signatures.
3. Check: it says `Subscription ... is disabled`.

## H. Production access, still nothing is sent

1. Owner: Developer Console → `DCMN Invoices` → **Production** → **Credentials** → show the **Access token**. Put it into `SQUARE_ACCESS_TOKEN` on both services, in place of the sandbox one.
2. Vlad: `SQUARE_ENVIRONMENT=production`. `square_check --locations`, then `SQUARE_LOCATION_IDS` with the offices the owner named. The first one is the default.
3. Vlad: `python3 manage.py square_setup`, then `python3 manage.py square_setup --apply --confirm production`.
4. Owner: Production → **Webhooks** → **Subscriptions** → `DCMN invoices` → **Signature key** into `SQUARE_WEBHOOK_SIGNATURE_KEY` on both services.
5. Check: `square_check --webhook-test` has no `FAIL`. The mode is `dry_run`.

Back: the state after G: `SQUARE_ENVIRONMENT=sandbox` and the sandbox token. Before it: `square_setup --disable --confirm production`.

## I. Dry run by the managers

1. Vlad: one login per person from the owner's list. Agents in `billing_panel`, managers in `billing_manager`. The owner's own login in `billing_owner` is there since F1. Each person sets an own password at `/admin/password_change/`.
2. Managers: on ZZ TEST records, open the panel, build an invoice, press **Run the dry run**. Nothing is sent.
3. Only with the owner's OK, for one hour: `INVOICES_TEST_ONLY=False`, the same on real records. The app only reads Square and Zoho. Then back to `True`.
4. Check: the panel finds the invoices that the managers know from Square. No new object in Square. No change in Zoho.

## J. The $1 check

1. Choose the address first. Look in Square (Customers → search the email). Best is an address of the owner or Vlad that has no profile there, for example a new plus-alias (`name+zztest@...`). If the address has a profile, the panel does not use it in test only (`this Square profile is not a test profile`): choose **None of these, create a new profile** and tick `I checked the list`. The test profile can be deleted in Square after the check.
2. Vlad, with the owner's OK: `INVOICES_MODE=live`, `INVOICES_TEST_ONLY=True`, `INVOICES_TEST_EMAILS` = **exactly the address of point 1**. An alias is another address: `name@...` on the list does not allow `name+zztest@...`. In this state no invoice can be over $1.00.
3. ZZ TEST record in Apostille Services with that email and a name that starts with ZZ TEST. Panel → other charge `Test charge` $1.00 → full payment → email → send. Check the email, the link, and `Unpaid` in Zoho.
4. With a manager login: **Cancel invoice**. Check `Canceled` in Zoho and the email of the cancel.
5. The same with a 50% deposit ($0.50 and $0.50). Do not pay. Cancel.
6. Only if the owner wants: the owner pays $1 and refunds it in Square. Zoho shows `Paid in Full`, then `Refunded`.

Back: `INVOICES_MODE=dry_run`.

## K. Gate: the other integration

1. For 24 hours after F and after J, Vlad and the owner list the Leads and Contacts that were created or changed, and read their timelines (M7).
2. The owner names the integration that fills Leads, its direction and what it starts.
3. **Until this is answered, `INVOICES_TEST_ONLY` stays `True`.**

## L. Prices, limits, people

1. Vlad: load the price list as a draft (done in F; running it again changes no approved price). Every price is **not** approved and nobody can use it:

   ```
   python3 manage.py billing_prices --load billing/data/price_seed.json
   python3 manage.py billing_prices --load billing/data/price_seed.json --apply
   ```

2. Vlad: the owner's own login is in the group `billing_owner` (made in F1).
3. Owner: `/admin/` → Square invoices → **Billing — Prices**. Open a price, check the amount, tick **Approved**, write in **Approval note** where the OK is (for example `email of Dec 20`), save. Amounts are in cents: `12500` is $125.00. To switch a price off, untick **Active**. **Suggest for** with a module name (for example `Apostille_Services`) puts the price into a new invoice of that module by itself. Nothing is suggested until this is filled: then each invoice starts empty.

   Owner, once per module: which price is the usual one? The quantity of the Zoho record goes on every suggested line, so in modules with a quantity only a price **per copy, document or page** may be suggested.

   | Module | Quantity of Zoho | Candidates |
   |---|---|---|
   | `Deals` | none, always 1 | `apostille-federal-standard` |
   | `Embassy_Legalization` | none, always 1 | `embassy-standard` |
   | `I_9_Verification` | none, always 1 | `i9-first` |
   | `Apostille_Services` | copies | `apostille-certificate`; not the prices per order |
   | `Notary_Services` | documents | `notary-document`; not the travel price |
   | `Triple_Seal_Apostilles` | copies | none of the list: the first copy has another price than the next ones |
   | `Translation_Services` | pages | none of the list, for the same reason |
   | `FINGERPRINT_SERVICES` | cards | none of the list, for the same reason |
   | `Get_A_Quote_Leads`, `Contacts` | none, always 1 | none |

4. Owner: **Billing — Discounts** → Add. Without a tick in **Roles** the form is refused: such a discount could not be used by anybody. Example, 10% for a follow-up order, at most $50.00, for agents and managers, on all services:

   | Field | Put |
   |---|---|
   | Code, Name | `follow-up-10`, `Follow-up 10%` |
   | Kind | `percent` (`manual` = the person types the amount and a reason) |
   | Percent bp | `1000` (hundredths of a percent: 1000 = 10%, 500 = 5%) |
   | Cap cents | `5000` ($50.00, the most it takes off one invoice) |
   | Service keys | nothing ticked = all services |
   | Roles | `agents and managers` |
   | Approved, Approval note | tick, and where the OK is |
5. Owner: **Billing — Control**: limits and due days.
6. Vlad and the owner: read the list of logins and groups of step I once more.
7. Vlad: check that the site cookies are secure, and once more (as in A3) that 10 wrong passwords for a test login refuse it for 10 minutes from this address and not from another one.
8. Check: a ZZ TEST order offers the approved prices and the discount.
9. Check: `square_check` → `prices` shows the number that is offered. `billing_prices --export` gives the list for the owner to read once more.

## M. Go live

1. Only after K and L. Vlad, with the owner's OK: `INVOICES_SOURCES_ALLOWED=Get_A_Quote_Leads,Apostille_Services,Contacts`, then `INVOICES_TEST_ONLY=False`.
2. Vlad: rename the buttons of these two modules (Z8 of the Zoho setup). Give the managers `INVOICES-MANAGER-GUIDE.md`.
3. Managers: go once through **Unlinked Square invoices** (`https://api.dcmobilenotary.net/billing/panel/unlinked/`) and put the open hand-made invoices of quotes, apostille orders and contacts on their records. For another module the page says `Invoices are not enabled for this module yet.`: leave these for point 5.
4. Vlad: after two quiet days `INVOICES_SOURCES_ALLOWED` empty (all ten) and the other seven buttons.
5. Managers: go through **Unlinked Square invoices** once more, for all modules.
6. Check every morning: the summary email. No `unknown`, no dead events, no blocked Zoho writes, no new Lead.

Back: `INVOICES_TEST_ONLY=True`. On the page of a record that is closed now, **Create Invoice** still lists its unpaid invoices: a manager can open and cancel them. Nothing new can be sent. Open invoices keep their payment updates in Square; Zoho gets them when it is off again.

## N. Gmail

N may run before M. Then `INVOICES_TEST_ONLY` stays `True` and only ZZ TEST clients get invoice buttons; after M it stays `False`. **Never change `INVOICES_TEST_ONLY` or `CRM_ENGINE_TEST_ONLY` for the Gmail test.** `CRM_ENGINE_TEST_ONLY` is `False` in production: `True` would stop the managers' Create buttons in Zoho.

1. Workspace administrator and Vlad: a company Workspace account owns the Apps Script project and a standard Google Cloud project (consent screen Internal). Vlad and the tester have company accounts and are Editors of the script. Django must run the release with the Gmail fixes of 21.12 (`feat/gmail-invoice-ready`): before it, the Gmail card does not open.
2. Vlad: set up the script, find the client ID and set the variables as in `django_dcmn/crm/gmail_addon/README.md`: the `CRM_GMAIL_*` variables on `Django`, `INVOICES_GMAIL_ENABLED=True` on both services, `CRM_GMAIL_ALLOWED_EMAILS` = the tester only.
3. Check with the tester on a ZZ TEST contact and order whose email is an external test mailbox from `INVOICES_TEST_EMAILS` (README, "Test on production with one person"). The tester sends nothing but the planned test invoice.
4. Rollout: private Marketplace listing and admin install for the managers (README, "Roll out to the managers"), then all managers' primary addresses into `CRM_GMAIL_ALLOWED_EMAILS`.

Back: `INVOICES_GMAIL_ENABLED=False` on both services hides the invoice buttons, or `CRM_GMAIL_ENABLED=False` on `Django` for the whole sidebar.

---

## If something looks wrong

| What you see | What it means | Do |
|---|---|---|
| `FAIL environment` | The token is for the other environment | Compare `SQUARE_ENVIRONMENT` and the token |
| `FAIL flags config_split` | The two services differ, or Celery does not run | Compare the variables, restart Celery, wait 2 minutes |
| `FAIL webhook two` | Two subscriptions have our address | Disable the old one in the Developer Console |
| `FAIL webhook_test HTTP_403` | The signature key is wrong | Copy the key again |
| `FAIL jobs events_late` | Events wait | Check the Celery service |
| `WARN jobs events_dead` | Events gave up after 3 days | `python3 manage.py billing_replay --dead` |
| One invoice is different in Zoho and Square | | `python3 manage.py billing_replay --invoice INV-...` |
| `WARN token expires_soon` | The token ends soon | The owner makes a new one, step H1 |
