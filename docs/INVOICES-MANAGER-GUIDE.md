# Square invoices: guide for managers

You create a Square invoice from the Zoho record or from the Gmail sidebar. Client details are filled in for you. Square sends the invoice, or you copy a link. When the client pays, Zoho updates by itself.

You need your own DCMN login. If you have none, or the page says `Your DCMN login may not use the invoice panel`, ask Vlad. Never use another person's login: every invoice is saved under the name of the person who sent it.

## 1. Open

- **Zoho:** open the order or the quote and click **Create Invoice**. It opens in a new tab.
- **Gmail** (from step N, Vlad says when): open the client's email. The sidebar shows the Zoho contact. Click **Create invoice**: the orders are shown. Click **Create invoice** on the right order. Only if there is no order, click **Invoice without an order** under the list. Such an invoice shows on the Contact only: no order shows its payment or its balance.
  - If several contacts match, choose the right one first.
  - If nobody matches, find the client by email or Zoho link, or click **Create Zoho contact**. Check the name before you press **Create**.
  - If the email is your own reply or comes from a no-reply address, use the search.

Sign in if the page asks. The same record opens after the login.

## 2. Screen 1: Invoice

1. **Existing invoices.** The page looks in Square first. Wait for the list.
   - **Please decide**: we found an invoice of this client that is on no order yet, or on their contact or quote. Choose `For this order` or `Not for this order`. Your answer is saved for this record. On a **contact** and on a **quote** the list also has invoices that already count on an order of this client: the line says where, for example `on Apostille Services …900003`. There the answer only says if it is the same charge (then the new one is an extra charge). It moves nothing from that order. On a quote the invoices of its orders stand under `This order`, with the name of the order.
   - The list is as Square and our records are now. If something changed after your review, the page looks again and you check and choose again.
   - `An invoice is already open` or `This order already has a payment`: stop and check. If a new charge is really needed, tick `This is an extra charge, not a duplicate` and write the reason.
2. **Who pays.** Check the name, email and phone. You can change them for this invoice only. The Zoho record does not change. `Zoho now has ...`: the record was corrected after you started this draft, and the draft still has the old email or phone. Press `Use it`, or leave it if the old one is right.
3. **Square customer.** If we find one profile with the same email, it is chosen. If we find several, or one that may be another person (only the phone fits, or another contact uses it), check the name and the email and choose: this profile, or `None of these, create a new profile` and the tick `I checked the list`. Never bill on the profile of another person. If the Square profile has another email, choose `Send to` that email or `Only give me the link`. To change an email in Square, edit the customer in Square, then press **Look again**.
4. **Items.** Choose the title. Check the suggested lines. Add items from the price list. Government fee, embassy fee, shipping and other charges are typed by you.
5. **Discount.** Only approved discounts are in the list. A discount lowers service lines only, never fees or shipping.
6. **Payment.** Choose `Full payment` or `50% deposit` and check the due dates. The box shows the total, the deposit and the balance.
7. Press **Review**.

## 3. Screen 2: Review

Nothing is sent yet. Read the recipient, the lines, the total and the due dates.

Choose how the client gets it:

- **Square emails the invoice.** This can not be undone.
- **Create it and give me the link.** Square sends nothing. You paste the link into your own email or message.

Press the send button once.

## 4. Screen 3: Done

You see the invoice number, the amounts and **Copy link**. Always send this link: it keeps working when an old Square link has expired.

If the page says `Still working`, you can close the window. The result will be a Note on the Zoho record.

## 5. What you see in Zoho

The section **Square** on the record: status, link, number, invoiced total, amount paid, balance due, next due date, and a list of all invoices of the order. DCMN fills these fields. Do not type in them: edits are overwritten.

| Status | Meaning |
|---|---|
| Unpaid | Sent, nothing is paid |
| Deposit Paid | The deposit is paid, the balance is open |
| Partially Paid | Some money is paid, it is still open |
| Paid in Full | Everything is paid |
| Partially Refunded, Refunded | Money was given back in Square |
| Canceled | Canceled. A paid deposit that was kept still shows in Amount Paid |
| Failed | Square stopped this invoice. Agents: tell a manager. Managers: tell Vlad |

The list **Square Invoices** says what is due next and what comes later: `due $195.00 by 2026-12-06, balance $195.00 by 2026-12-17` means that only the deposit is asked for now. **Square Balance Due** is everything that is still open.

Start the work only when the status allows it. The views **Square: balance due** and **Square: overdue** list the orders that still owe money.

On a Contact you see only invoices that were made without an order. On a quote you also see the invoices of its orders.

**Old invoices made by hand in Square show in Zoho only after somebody attaches them to a record.** You attach one with `For this order` in the panel, or a manager does it on the page **Unlinked Square invoices** (`https://api.dcmobilenotary.net/billing/panel/unlinked/`).

## 6. Change, cancel, refund

- A sent invoice can not be edited. A manager opens it with **Details** and presses **Cancel and make a corrected one**. The new draft opens on the record of that invoice. If you have an unsent draft there, the page says that it will be replaced.
- **The client changed the email before paying:** the invoice goes on with the old one. Copy the link of the invoice and send it to the new address. If Square must email it, a manager cancels it and makes a corrected one after the email of the customer was changed in Square.
- **Cancel invoice** is for managers. Square emails the client if the invoice was sent by email. A paid deposit is kept.
- **Refunds are made in Square only.** Zoho then updates by itself.
- An invoice made by hand in Square is canceled in Square, not here.

## 7. Limits

| | Agent | Manager |
|---|---|---|
| One invoice | $5,000 | $25,000 |
| One typed fee or charge | $1,500 | $10,000 |

The owner can change these numbers. An order takes at most 3 invoices in one hour. A total is at least $1.00.

## 8. When something is not normal

| The page says | What you do |
|---|---|
| `Nothing was sent.` and a reason | Nothing went to the client. Check the draft, press **Review**, send again |
| `Square did not answer in time. We are checking.` | Do **not** make another invoice, also not in Square. Wait for the Note |
| `... is sending an invoice for this client now` | Another person is sending. Wait for the result |
| `This draft was changed in another window.` | Reload the page |
| `A new or changed invoice was found` | Read the list again. Somebody made or changed an invoice |
| `Please sign in again to send.` | Sign in. Your draft is saved |
| `New invoices are paused` | Read the reason and ask the owner. Payments still update |
| `Square is not answering` | Try again in some minutes. Do not make the invoice by hand at the same time |
| `Test mode` | Only ZZ TEST records work now, with a name that starts with ZZ TEST and an email of the test list |
| `The Square profile changed, or another one with this email or phone was just made` | Open the invoice, read **Square customer** again, choose, send again |
| `This Square profile is also used for another contact.` | Two clients share an email or a phone. Check the name: use this profile, or `None of these, create a new profile` |
| The profile in Square is another person | Choose `None of these, create a new profile`. If the wrong one was billed: a manager cancels it and makes a corrected one |
| `DCMN hit an error` | Nothing was duplicated. Try once more, then tell Vlad |

## 9. Four rules

1. One login per person. Sign out on a shared computer.
2. Never type card numbers anywhere. The client pays on the Square page.
3. Before you make an invoice by hand in Square, look at the record in Zoho. After go-live, use the panel.
4. Not sure if it is a duplicate? Do not send. Ask a manager.
