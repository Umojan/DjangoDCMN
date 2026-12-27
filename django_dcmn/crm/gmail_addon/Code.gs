const API_ROOT = 'https://api.dcmobilenotary.net/api/crm/v1/';
const BILLING_API_ROOT = 'https://api.dcmobilenotary.net/api/billing/v1/';
const PANEL_ROOT = 'https://api.dcmobilenotary.net/crm/panel/';
const BILLING_PANEL_ROOT = 'https://api.dcmobilenotary.net/billing/panel/';
const BOOKING_PANEL_ROOT = 'https://api.dcmobilenotary.net/booking/panel/';
const ZOHO_ROOT = 'https://crm.zoho.com/crm/';

function onHomepage() {
  return messageCard_('Open a customer email to find their records in Zoho.');
}

function onGmailMessage(event) {
  return loadContext_(event, {}).card;
}

// Every button of the context card: its parameters are the state of the next card.
function chooseContact(event) {
  return refresh_(loadContext_(event, event?.commonEventObject?.parameters || {}));
}

function findClient(event) {
  const query = formValue_(event, 'query');
  return query ? refresh_(loadContext_(event, {query})) : notify_('Enter an email address or a Zoho link.');
}

// A button keeps the card it was pressed on when the answer is an error: the search field and the contact stay.
function refresh_(result) {
  return result.error ? notify_(result.error) : update_(result.card);
}

function confirmNewClient(event) {
  const {email, name} = event?.commonEventObject?.parameters || {};
  const {first, last} = splitName_(name);
  const section = CardService.newCardSection().setHeader('New Zoho contact')
    .addWidget(textInput_('first_name', 'First name', first))
    .addWidget(textInput_('last_name', 'Last name', last))
    .addWidget(textInput_('email', 'Email', email || ''))
    .addWidget(actionButton_('Create', 'createClient', {}));
  return CardService.newActionResponseBuilder()
    .setNavigation(CardService.newNavigation().pushCard(newCard_().addSection(section).build())).build();
}

function createClient(event) {
  const payload = {
    email: formValue_(event, 'email'),
    first_name: formValue_(event, 'first_name'),
    last_name: formValue_(event, 'last_name')
  };
  if (!payload.email || !payload.last_name) {
    return notify_('Enter the last name and the email.');
  }
  const answer = callApi_('gmail/contact/', payload, BILLING_API_ROOT);
  if (!answer.ok || !answer.contact) {
    return notify_(responseMessage_(answer, 'create the contact'));
  }
  const section = CardService.newCardSection().setHeader('Zoho contact')
    .addWidget(paragraph_(answer.created ? 'The contact is created.' : 'This contact is already in Zoho.'));
  addContact_(section, answer.contact);
  addDirectInvoice_(section, answer);
  return CardService.newActionResponseBuilder()
    .setNavigation(CardService.newNavigation().popToRoot().updateCard(newCard_().addSection(section).build())).build();
}

// The form of a new order. For a client who is in Zoho already only the order is asked.
function newOrder(event) {
  const {email, name, contactId, contactName, services, query} = event?.commonEventObject?.parameters || {};
  const messageId = event?.gmail?.messageId;
  const choices = parse_(services || '');
  if (!messageId || !Array.isArray(choices)) {
    return notify_('Reopen the message to create an order.');
  }
  const section = CardService.newCardSection().setHeader('New Zoho order');
  const list = CardService.newSelectionInput().setType(CardService.SelectionInputType.DROPDOWN)
    .setFieldName('service').setTitle('Service').addItem('Choose a service', '', true);
  choices.forEach(({key, label}) => list.addItem(label, key, false));
  section.addWidget(list);
  if (contactId) {
    section.addWidget(paragraph_('Client: ' + (contactName || 'Unnamed contact')));
  } else {
    const {first, last} = splitName_(name);
    section.addWidget(textInput_('first_name', 'First name', first));
    section.addWidget(textInput_('last_name', 'Last name', last));
  }
  section.addWidget(textInput_('email', 'Email', email || ''));
  section.addWidget(textInput_('phone', 'Phone (optional)', ''));
  section.addWidget(textInput_('comment', 'Comment (optional)', subject_(event)).setMultiline(true));
  section.addWidget(actionButton_('Create order', 'createOrder', given_({contactId, messageId, query})));
  return CardService.newActionResponseBuilder()
    .setNavigation(CardService.newNavigation().pushCard(newCard_().addSection(section).build())).build();
}

// From the form, or again with the same answers: `payload` holds them. The server never makes the same order twice.
function createOrder(event) {
  const {contactId, messageId, payload, query} = event?.commonEventObject?.parameters || {};
  const order = parse_(payload || '') || {
    api_version: 'gm.v1',
    message_id: messageId,
    service: formValue_(event, 'service'),
    contact_id: contactId || '',
    first_name: formValue_(event, 'first_name'),
    last_name: formValue_(event, 'last_name'),
    email: formValue_(event, 'email'),
    phone: formValue_(event, 'phone'),
    comment: formValue_(event, 'comment')
  };
  if (!order.service) {
    return notify_('Choose a service.');
  }
  if (!order.contact_id && (!order.last_name || !order.email)) {
    return notify_('Enter the last name and the email.');
  }
  const answer = callApi_('gmail/order/', order, BILLING_API_ROOT);
  if (!answer.ok || !Array.isArray(answer.orders)) {
    return notify_(responseMessage_(answer, 'create the order'));
  }
  return CardService.newActionResponseBuilder()
    .setNavigation(CardService.newNavigation().popToRoot().updateCard(orderCard_(answer, order, query))).build();
}

// `query`: how the client was found by hand, for the way back to the same client.
function orderCard_(answer, order, query) {
  const section = CardService.newCardSection().setHeader('Zoho order').addWidget(paragraph_(answer.message));
  answer.orders.forEach(record => addRecord_(section, record));
  if (answer.state !== 'created') {
    const waiting = ['running', 'busy'].includes(answer.state);     // busy: this order is not started yet
    const next = waiting
      ? {...order, check: answer.state === 'running'}
      : {...order, check: false, create_new: true, after: answer.after || ''};
    section.addWidget(actionButton_(waiting ? 'Check again' : 'Create a new order anyway', 'createOrder',
      given_({payload: JSON.stringify(next), query})));
    section.addWidget(actionButton_('Back to the client', 'chooseContact',
      given_({contactId: order.contact_id, query, orders: '1'})));
  }
  return newCard_().addSection(section).build();
}

function openServicePanel(event) {
  const {module, id} = event?.commonEventObject?.parameters || {};
  if (!module || !id) {
    return notify_('Reopen the message to refresh its Zoho records.');
  }
  const answer = callApi_('panel-links/', {action: 'add_service', source: {module, id}}, API_ROOT);
  if (!answer.ok || !allowedLink_(answer.url, PANEL_ROOT)) {
    return notify_(answer.ok ? 'The service panel is unavailable.' : responseMessage_(answer, 'open the service panel'));
  }
  return CardService.newActionResponseBuilder().setOpenLink(overlay_(answer.url)).build();
}

// {card} of the context, or {card, error} with the error alone on a card.
function loadContext_(event, state) {
  const gmail = event && event.gmail;
  if (!gmail || !gmail.accessToken || !gmail.messageId) {
    return {card: onHomepage()};
  }
  let parties;
  try {
    GmailApp.setCurrentMessageAccessToken(gmail.accessToken);
    parties = messageParties_(GmailApp.getMessageById(gmail.messageId));
  } catch (_) {
    return failure_('Reopen the message to allow access to its sender.');
  }
  const answer = callApi_('gmail/context/', {
    api_version: 'gm.v1',
    from: parties.from.length === 1 ? parties.from[0].email : '',
    to: parties.to.map(party => party.email),
    reply_to: parties.replyTo.length === 1 ? parties.replyTo[0].email : '',
    orders: state.orders === '1',
    query: state.query || ''
  }, BILLING_API_ROOT);
  if (!answer.ok || !Array.isArray(answer.contacts) || !Array.isArray(answer.records)) {
    return failure_(responseMessage_(answer, 'load Zoho records'));
  }
  const known = [...parties.from, ...parties.replyTo, ...parties.to];
  const party = known.find(candidate => candidate.email === answer.sender);
  return {card: contextCard_(answer, state, party ? party.name : '')};
}

function failure_(text) {
  return {card: messageCard_(text), error: text};
}

// The first line of a new order's comment, which the manager may change.
function subject_(event) {
  try {
    GmailApp.setCurrentMessageAccessToken(event.gmail.accessToken);
    const subject = GmailApp.getMessageById(event.gmail.messageId).getSubject();
    return subject ? 'Email subject: ' + Array.from(String(subject)).slice(0, 300).join('') : '';
  } catch (_) {
    return '';
  }
}

// From, Reply-To and To of the message: the metadata scope only, never its text.
function messageParties_(message) {
  const header = read => {
    try {
      return addresses_(read());
    } catch (_) {
      return [];
    }
  };
  const to = header(() => message.getTo());
  return {
    from: addresses_(message.getFrom()),
    to: to.length > 20 ? [] : to,
    replyTo: header(() => message.getReplyTo())
  };
}

// [{email, name}]. A header with a part that can not be read has no addresses: a wrong client is worse than none.
function addresses_(header) {
  const parts = String(header || '').match(/(?:"(?:\\.|[^"\\])*"|[^,"])+/g) || [];
  const parties = parts.map(part => part.trim()).filter(Boolean).map(part => {
    const bracketed = part.match(/^(.*)<([^<>]+)>$/);
    const email = (bracketed ? bracketed[2] : part).trim().toLowerCase();
    const name = bracketed ? bracketed[1].trim().replace(/^"(.*)"$/, '$1').replace(/\\(.)/g, '$1').trim() : '';
    return {email, name};
  });
  return parties.every(party => /^[^\s<>,;@"]+@[^\s<>,;@"]+$/.test(party.email)) ? parties : [];
}

// "Jane Q. Doe" and "Doe, Jane Q."; one word is a last name, which Zoho needs.
function splitName_(name) {
  const text = String(name || '').replace(/\s+/g, ' ').trim();
  if (!text || text.includes('@')) {
    return {first: '', last: ''};
  }
  const reversed = text.match(/^([^,]+), ?([^,]+)$/);
  if (reversed) {
    return {first: reversed[2].trim(), last: reversed[1].trim()};
  }
  const space = text.indexOf(' ');
  return space < 0 ? {first: '', last: text} : {first: text.slice(0, space), last: text.slice(space + 1)};
}

function formValue_(event, name) {
  const value = event?.commonEventObject?.formInputs?.[name]?.stringInputs?.value?.[0];
  return String(value || '').trim();
}

function callApi_(path, payload, root) {
  try {
    const identity = ScriptApp.getIdentityToken();
    if (!identity) {
      return {ok: false, status: 401};
    }
    const response = UrlFetchApp.fetch(root + path, {
      method: 'post',
      contentType: 'application/json',
      headers: {Authorization: 'Bearer ' + identity},
      payload: JSON.stringify(payload),
      followRedirects: false,
      muteHttpExceptions: true
    });
    const status = response.getResponseCode();
    const answer = parse_(response.getContentText());
    return status === 200 && answer ? answer : {ok: false, status, message: answer && answer.message};
  } catch (_) {
    return {ok: false};
  }
}

function parse_(text) {
  try {
    const value = JSON.parse(text);
    return value && typeof value === 'object' ? value : null;
  } catch (_) {
    return null;
  }
}

function responseMessage_({status, message}, action) {
  if (status === 401 || status === 403) {
    return 'Your Google account does not have access to this action.';
  }
  if (status === 404 && action !== 'open the service panel') {
    return 'The Gmail integration is currently disabled.';
  }
  return message || 'Could not ' + action + '. Try again shortly.';
}

function newCard_() {
  return CardService.newCardBuilder().setHeader(CardService.newCardHeader().setTitle('DC Mobile Notary'));
}

function paragraph_(text) {
  return CardService.newTextParagraph().setText(String(text).replace(/[&<>]/g, char => (
    {'&': '&amp;', '<': '&lt;', '>': '&gt;'}[char]
  )));
}

function messageCard_(text) {
  return newCard_().addSection(CardService.newCardSection().addWidget(paragraph_(text))).build();
}

function allowedLink_(url, prefix) {
  return typeof url === 'string' && url.startsWith(prefix);
}

function update_(card) {
  return CardService.newActionResponseBuilder()
    .setNavigation(CardService.newNavigation().updateCard(card)).build();
}

function notify_(text) {
  return CardService.newActionResponseBuilder()
    .setNotification(CardService.newNotification().setText(text)).build();
}

function overlay_(url) {
  return CardService.newOpenLink().setUrl(url).setOpenAs(CardService.OpenAs.OVERLAY);
}

function textInput_(name, title, value) {
  return CardService.newTextInput().setFieldName(name).setTitle(title).setValue(value);
}

function actionButton_(label, callback, parameters) {
  return CardService.newTextButton().setText(label).setOnClickAction(
    CardService.newAction().setFunctionName(callback).setParameters(parameters)
  );
}

function zohoButton_(label, url) {
  return CardService.newTextButton().setText(label).setOpenLink(CardService.newOpenLink().setUrl(url));
}

function invoiceButton_(label, url) {
  return CardService.newTextButton().setText(label).setOpenLink(overlay_(url));
}

// The parameters of a button: strings only, and only the ones that are set.
function given_(values) {
  return Object.fromEntries(Object.entries(values).filter(([, value]) => value));
}

function state_(state, changes) {
  return given_({contactId: state.contactId, orders: state.orders, query: state.query, ...changes});
}

function contextCard_(answer, state, senderName) {
  const {contacts, records, partial} = answer;
  const invoices = answer.invoices || {};
  const card = newCard_();
  if (partial) {
    card.addSection(CardService.newCardSection().addWidget(paragraph_('Some Zoho records could not be loaded.')));
  }
  const selected = contacts.find(contact => String(contact.id) === state.contactId)
    || (contacts.length === 1 ? contacts[0] : null);
  const noContact = !contacts.length && records.length > 0;
  const section = CardService.newCardSection().setHeader('Zoho contact');
  if (selected) {
    addContact_(section, selected);
    addNewOrder_(section, answer, {
      name: senderName, contactId: String(selected.id), contactName: selected.name, query: state.query
    });
    if (contacts.length > 1) {
      section.addWidget(actionButton_('Choose another contact', 'chooseContact', state_(state, {contactId: ''})));
    }
  } else if (contacts.length) {
    section.addWidget(paragraph_('More than one contact matches. Choose the customer.'));
    contacts.forEach(contact => {
      section.addWidget(actionButton_(contact.name || 'Unnamed contact', 'chooseContact', state_(state, {
        contactId: String(contact.id)
      })));
    });
  } else if (noContact) {
    section.addWidget(paragraph_(records.every(record => record.module === 'Leads')
      ? 'This client is a lead in Zoho, with no contact and no active order.'
      : 'No Zoho contact is linked to these orders.'));
  } else {
    section.addWidget(paragraph_(notFound_(answer, state)));
    addSearch_(section, answer, senderName, state.query);
  }
  const unread = partial && !contacts.length && !records.length;   // not the same as no orders: a button to try again
  if ((!answer.orders || unread) && (selected || (!contacts.length && (answer.sender || state.query)))) {
    const load = state_(state, {contactId: selected ? String(selected.id) : '', orders: '1'});
    if (selected && allowedLink_(selected.invoice_url, BILLING_PANEL_ROOT)) {
      section.addWidget(actionButton_('Create invoice', 'chooseContact', load));   // first the order to bill
    }
    section.addWidget(actionButton_('Show orders', 'chooseContact', load));
  }
  card.addSection(section);
  let matching = [];
  if (answer.orders && (selected || noContact)) {
    matching = records;
    if (selected) {
      matching = records.filter(record =>
        String(record.contact_id) === String(selected.id) || (contacts.length === 1 && !record.contact_id)
      );
    }
    addRecordSections_(card, matching, state_(state, {contactId: selected ? String(selected.id) : ''}),
      Number(state.recordPage));
    if (selected && allowedLink_(selected.invoice_url, BILLING_PANEL_ROOT)) {
      const direct = CardService.newCardSection();
      addDirectInvoice_(direct, selected);
      card.addSection(direct);
    }
    if (noContact) {
      const search = CardService.newCardSection();
      addSearch_(search, answer, senderName, state.query);
      card.addSection(search);
    }
  }
  const hasInvoice = [selected, ...matching].some(item => item && allowedLink_(item.invoice_url, BILLING_PANEL_ROOT));
  if (invoices.message && (!hasInvoice || invoices.pause_reason)) {
    const square = CardService.newCardSection().setHeader('Square');
    square.addWidget(paragraph_(invoices.message));
    card.addSection(square);
  }
  return card.build();
}

function addContact_(section, contact) {
  section.addWidget(paragraph_(contact.name || 'Unnamed contact'));
  if (allowedLink_(contact.record_url, ZOHO_ROOT)) {
    section.addWidget(zohoButton_('Open contact in Zoho', contact.record_url));
  }
}

// Its money shows on the Contact only, so it stands under the orders.
function addDirectInvoice_(section, contact) {
  if (allowedLink_(contact.invoice_url, BILLING_PANEL_ROOT)) {
    section.addWidget(invoiceButton_('Invoice without an order', contact.invoice_url));
  }
  if (allowedLink_(contact.appointment_url, BOOKING_PANEL_ROOT)) {
    section.addWidget(invoiceButton_('Appointment without an order', contact.appointment_url));
  }
}

function notFound_(answer, state) {
  const searched = state.query || answer.sender;
  if (!searched) {
    return 'The sender is not a client address.';
  }
  const what = answer.orders && !answer.partial ? 'No Zoho contact or active order' : 'No Zoho contact';
  return what + ' matches ' + searched + '.';
}

// The new order is for the client of this card: the chosen contact, or the address that has none.
function addNewOrder_(section, answer, {name, contactId, contactName, query}) {
  const {allowed, email, services} = answer.create_order || {};
  if (allowed && Array.isArray(services) && (contactId || email)) {
    section.addWidget(actionButton_('Create Zoho Order', 'newOrder', given_({
      email, name: email === answer.sender ? name : '', contactId, contactName, query,
      services: JSON.stringify(services)
    })));
  }
}

// No contact was found: a search by hand, and a new order or contact for a client address.
function addSearch_(section, answer, senderName, query) {
  const create = answer.create_contact || {};
  section.addWidget(textInput_('query', 'Find by email or Zoho link', ''));
  section.addWidget(actionButton_('Find', 'findClient', {}));
  addNewOrder_(section, answer, {name: senderName, query});
  if (answer.sender && create.allowed) {
    section.addWidget(actionButton_('Create Zoho contact', 'confirmNewClient', {
      email: answer.sender, name: senderName
    }));
  } else if (create.message) {
    section.addWidget(paragraph_(create.message));
  }
}

function addRecordSections_(card, records, state, recordPage) {
  const pageSize = 15;
  const ordered = [...records.filter(record => !record.closed), ...records.filter(record => record.closed)];
  const endPage = Math.max(0, Math.ceil(ordered.length / pageSize) - 1);
  const page = Number.isInteger(recordPage) ? Math.max(0, Math.min(endPage, recordPage)) : 0;
  const start = page * pageSize;
  const end = Math.min(start + pageSize, ordered.length);
  const section = CardService.newCardSection().setHeader('Zoho records');
  if (!ordered.length) {
    section.addWidget(paragraph_('No matching records.'));
  }
  if (endPage) {
    section.addWidget(paragraph_('Records ' + (start + 1) + '–' + end + ' of ' + ordered.length));
  }
  const shown = ordered.slice(start, end);
  shown.filter(record => !record.closed).forEach(record => addRecord_(section, record));
  const closed = shown.filter(record => record.closed);
  if (closed.length) {
    section.addWidget(paragraph_('Closed orders'));
    closed.forEach(record => addRecord_(section, record));
  }
  if (endPage) {
    const paging = CardService.newButtonSet();
    if (page > 0) {
      paging.addButton(actionButton_('Previous', 'chooseContact', {...state, recordPage: String(page - 1)}));
    }
    if (page < endPage) {
      paging.addButton(actionButton_('Next', 'chooseContact', {...state, recordPage: String(page + 1)}));
    }
    section.addWidget(paging);
  }
  card.addSection(section);
}

function addRecord_(section, record) {
  section.addWidget(paragraph_([record.module_label, record.name, record.stage].filter(Boolean).join(' · ')));
  const buttons = CardService.newButtonSet();
  const hasLink = allowedLink_(record.record_url, ZOHO_ROOT);
  const hasInvoice = allowedLink_(record.invoice_url, BILLING_PANEL_ROOT);
  const hasAppointment = allowedLink_(record.appointment_url, BOOKING_PANEL_ROOT);
  if (hasLink) {
    buttons.addButton(zohoButton_('Open in Zoho', record.record_url));
  }
  if (record.actionable) {
    buttons.addButton(actionButton_('Add service…', 'openServicePanel', {
      module: record.module, id: String(record.id)
    }));
  }
  if (hasInvoice) {
    buttons.addButton(invoiceButton_('Create invoice', record.invoice_url));
  }
  if (hasAppointment) {
    buttons.addButton(invoiceButton_('Book appointment', record.appointment_url));
  }
  if (hasLink || record.actionable || hasInvoice || hasAppointment) {
    section.addWidget(buttons);
  }
}
