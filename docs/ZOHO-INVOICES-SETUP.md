# Zoho setup for Square invoices: exact steps, checks, rollback

This is step B of `INVOICES-OWNER-CHECKLIST.md`. **Nothing here has been done.** Every step that writes to Zoho needs Vlad's OK at that moment, and the owner's agreement when staff will see it.

- Org: `org882204370`. Commands run in the shell of the Django service (`railway ssh --service Django`), with all invoice flags off.
- The code writes only fields whose name starts with `Square_`, and Notes. Every write sends `"trigger": []`. It never writes a stage, a payment field, an amount, a tracking id or a quote status, and never creates an order.
- Switches, without any Zoho change: `INVOICES_ZOHO_WRITEBACK=False` stops all Zoho writes of invoices. `INVOICES_ENABLED=False` switches the panel off, so a button only shows one sentence.
- Not on Leads (label "Square to Zoho CRM"): an unknown integration fills that module. Do not add fields or buttons there.

## Z1. Look first (no writes)

1. Setup → Company Details: write down the edition.
2. Setup → Modules and Fields: for each of the ten modules write down the number of custom fields. Each gets 8 more (Contacts 9). The largest will have about 38. The cap of the Professional edition is 155.
3. Check that no field starts with `Square_` yet.
4. Find or make one **ZZ TEST** record in each of the ten modules. The client name must start with `ZZ TEST`. Write down the ids. They are used in Z3 and Z7.

## Z2. Fields (Vlad, owner OK)

81 fields. The same eight on `Deals`, `Apostille_Services`, `Embassy_Legalization`, `Translation_Services`, `FINGERPRINT_SERVICES`, `Notary_Services`, `I_9_Verification`, `Triple_Seal_Apostilles`, `Get_A_Quote_Leads` and `Contacts`, and one more on `Contacts`. Tooltip of all: `Set by DCMN; edits overwritten`.

| API name | Label | Type |
|---|---|---|
| `Square_Invoice_Status` | Square Invoice Status | picklist: Unpaid, Deposit Paid, Partially Paid, Paid in Full, Partially Refunded, Refunded, Canceled, Failed |
| `Square_Invoice_Link` | Square Invoice Link | website |
| `Square_Invoice_Number` | Square Invoice Number | text 40 |
| `Square_Invoiced_Total` | Square Invoiced Total | currency 16, 2 decimals |
| `Square_Amount_Paid` | Square Amount Paid | currency 16, 2 decimals |
| `Square_Balance_Due` | Square Balance Due | currency 16, 2 decimals |
| `Square_Next_Due` | Square Next Due | date |
| `Square_Invoices` | Square Invoices | multi-line, small (2000) |
| `Square_Customer_ID` (Contacts only) | Square Customer ID | text 60 |

1. Plan. It only reads. It must show 81 `ADD` and no `MISMATCH` or `BLOCKED`:

   ```
   python3 manage.py zoho_schema
   ```

2. Canary, one field. It proves that Zoho takes the currency body:

   ```
   ZOHO_SCHEMA_APPLY_ALLOWED=1 python3 manage.py zoho_schema --apply --confirm-org org882204370 --module Triple_Seal_Apostilles --only Square_Amount_Paid
   ```

   Expected: `CREATED Square_Amount_Paid`. **If Zoho refuses, stop.** The fallback is a small code change (`double`, length 16, 2 decimals), not another try by hand.

3. The rest of Triple Seal, then each module, one command at a time. Read the output before the next one:

   ```
   ZOHO_SCHEMA_APPLY_ALLOWED=1 python3 manage.py zoho_schema --apply --confirm-org org882204370 --module Triple_Seal_Apostilles
   ```

   Then the same with `--module` `I_9_Verification`, `Notary_Services`, `Translation_Services`, `Embassy_Legalization`, `FINGERPRINT_SERVICES`, `Apostille_Services`, `Deals`, `Get_A_Quote_Leads`, `Contacts`.

4. Check, then let the code know the new fields:

   ```
   python3 manage.py zoho_schema --verify
   python3 manage.py shell -c "from crm.tasks import refresh_zoho_schema; print(refresh_zoho_schema())"
   python3 manage.py square_check
   ```

   Expected in `square_check`: `PASS zoho fields: The 81 Square fields are known.` The Square lines are FAIL or SKIP until there is a token. That is fine in this step. If the second command prints `skipped`, all Zoho background work is off and `zoho fields` may stay `FAIL` until step F: run both commands again there, when invoices are on. `zoho_schema --verify` is the check of this step.

5. Make sure that `ZOHO_SCHEMA_APPLY_ALLOWED` is not set in Railway.

Rollback: mark the fields as unused in Setup → Modules and Fields. The code then skips them and reports the record as blocked. Nothing breaks.

## Z3. Prove that no workflow rule runs (M6)

Before the first real write, for one ZZ TEST record of **each** of the ten modules:

1. Write one new field and empty it again (put in the module and the record id):

   ```
   python3 manage.py shell -c "from crm import zoho; zoho.update('Deals', 'RECORD_ID', {'Square_Invoice_Number': 'M6'}, trigger=[]); zoho.update('Deals', 'RECORD_ID', {'Square_Invoice_Number': None}, trigger=[])"
   ```

2. Open the record in Zoho → Timeline. Expected: two field changes and nothing else. No workflow rule, no function, no email, no new record.
3. Write down the result for each module.

If any rule ran: stop and tell Vlad. Invoices stay off for that module (`INVOICES_SOURCES_ALLOWED` without it).

## Z4. Layouts (Vlad, owner sees the result)

In each of the ten layouts (Setup → Modules and Fields → module → layout):

1. Add a section **Square**, two columns, below the payment fields.
2. Move the fields into it, in the order of the table in Z2. `Square Invoices` full width; if Zoho does not offer that in a two-column section, put it last in the right column.
3. Field permissions: readable for Administrator and Standard, writable for the shared API login. No field is mandatory, also not by a layout rule.
4. Save a ZZ TEST record by hand. It must save without an error.

Rollback: remove the section from the layout. The data stays.

## Z5. Views

Two custom views on each of the eight order modules and on Get A Quote Leads (18 views), shared with all staff:

| View | Criteria |
|---|---|
| `Square: balance due` | Square Balance Due > 0 |
| `Square: overdue` | Square Balance Due > 0 **and** Square Next Due is before today (in Zoho: `till yesterday`) |

Columns: name, client, Square Invoice Status, Square Invoiced Total, Square Amount Paid, Square Balance Due, Square Next Due, Square Invoice Link.

Rollback: delete the view.

## Z6. Related lists

No new related list. On **Contacts** and on **Get A Quote Leads** add the columns `Square Invoice Status` and `Square Balance Due` to the existing related lists of orders.

## Z7. Buttons

Nine URL buttons. For each: Setup → Modules and Fields → module → Buttons → New Button. Label `TEST · Create Invoice`. Page **In Record**, position **Details**. Action **Open a URL**, in a **new tab**. Profiles Administrator and Standard. No Deluge, no Connection, no key.

| Module | URL before the merge field |
|---|---|
| FBI Background Checks (`Deals`) | `https://api.dcmobilenotary.net/billing/panel/?module=Deals&id=` |
| Apostille Services | `https://api.dcmobilenotary.net/billing/panel/?module=Apostille_Services&id=` |
| Embassy Legalization | `https://api.dcmobilenotary.net/billing/panel/?module=Embassy_Legalization&id=` |
| Translation Services | `https://api.dcmobilenotary.net/billing/panel/?module=Translation_Services&id=` |
| FINGERPRINT SERVICES | `https://api.dcmobilenotary.net/billing/panel/?module=FINGERPRINT_SERVICES&id=` |
| Notary Services | `https://api.dcmobilenotary.net/billing/panel/?module=Notary_Services&id=` |
| I-9 Verification | `https://api.dcmobilenotary.net/billing/panel/?module=I_9_Verification&id=` |
| Triple Seal Apostilles | `https://api.dcmobilenotary.net/billing/panel/?module=Triple_Seal_Apostilles&id=` |
| Get A Quote Leads | `https://api.dcmobilenotary.net/billing/panel/?module=Get_A_Quote_Leads&id=` |

After `id=` insert the **record id** merge field of that module: type `#` or use the field list of the editor, and take the one that ends with `Id`. Do not type it by hand: Zoho writes it in its own way. Known example, proven on 2026-11-30: `${Get A Quote Leads.Get A Quote Leads Id}`. Expected for Apostille: `${Apostille Services.Apostille Services Id}`.

No button on Contacts (it is only the Gmail home for an invoice without an order). No button on Leads.

The shared "Customer Service" login is an Administrator, so a button is visible to everybody as soon as it exists. That is safe: the panel needs a personal DCMN login, and the flags decide what it does.

Check M3, part 1 (flags off), for one ZZ TEST record per module:

- a new tab opens;
- the address has the right `module=` and the number of this record after `id=`;
- the page says `Square invoices are switched off. Nothing was created.`

Check M3, part 2 (step F of the checklist, when the panel is on): the header shows the client and the title of the same record. Do it for all nine.

Rollback: the flags. Deleting a button is only cleanup.

## Z8. At go-live (step M of the checklist)

1. First `Get_A_Quote_Leads` and `Apostille_Services`: rename `TEST · Create Invoice` to `Create Invoice`.
2. After two quiet days: the other seven.
3. Share `INVOICES-MANAGER-GUIDE.md`.

Rollback: `INVOICES_TEST_ONLY=True`. Renaming back is optional.
