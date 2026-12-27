import {readFileSync} from 'node:fs';
import assert from 'node:assert/strict';
import test from 'node:test';
import {runInNewContext} from 'node:vm';

const source = readFileSync(new URL('../gmail_addon/Code.gs', import.meta.url), 'utf8');
const manifest = JSON.parse(readFileSync(new URL('../gmail_addon/appsscript.json', import.meta.url), 'utf8'));
const event = {gmail: {accessToken: 'temporary-token', messageId: 'message'}};

function cardBuilder(kind) {
  const calls = [];
  const card = new Proxy({}, {
    get(_, method) {
      if (method === 'toJSON' || method === 'build') {
        return () => ({kind, calls});
      }
      return (...args) => {
        calls.push([method, ...args]);
        return card;
      };
    }
  });

  return card;
}

function setup({sender = 'Example Customer <CLIENT@example.test>', to = 'Office <office@dcmn.test>', replyTo = '',
                response = {}, status = 200} = {}) {
  const requests = [];
  const context = {
    CardService: new Proxy({OpenAs: {OVERLAY: 'OVERLAY'}, SelectionInputType: {DROPDOWN: 'DROPDOWN'}}, {
      get(target, key) {
        return key in target ? target[key] : () => cardBuilder(key);
      }
    }),
    GmailApp: {
      setCurrentMessageAccessToken(token) { assert.equal(token, 'temporary-token'); },
      getMessageById(id) {
        assert.equal(id, 'message');
        return {
          getFrom: () => sender,
          getTo: () => {
            if (to === null) { throw new Error('no access'); }
            return to;
          },
          getReplyTo: () => replyTo,
          getSubject: () => 'Birth certificate'
        };
      }
    },
    ScriptApp: {getIdentityToken: () => 'mock-id-token'},
    UrlFetchApp: {
      fetch(url, options) {
        requests.push({url, options});
        return {getResponseCode: () => status, getContentText: () => JSON.stringify(response)};
      }
    }
  };
  runInNewContext(source, context);
  return {context, requests};
}

const panel = 'https://api.dcmobilenotary.net/billing/panel/';
const booking = 'https://api.dcmobilenotary.net/booking/panel/';
const invoices = {enabled: true, message: '', pause_reason: ''};
const contacts = [
  {id: 'a', name: 'First customer', invoice_url: panel + '?module=Contacts&id=a&from=gmail'},
  {id: 'b', name: 'Second customer', invoice_url: panel + '?module=Contacts&id=b&from=gmail'}
];
const records = [
  {id: '1', module: 'Deals', module_label: 'FBI', name: '<record A>', contact_id: 'a', actionable: true,
    invoice_url: panel + '?module=Deals&id=1&from=gmail'},
  {id: '2', module: 'Deals', module_label: 'FBI', name: 'Record B', contact_id: 'b'}
];
const none = {
  ok: true, sender: 'client@example.test', contacts: [], records: [], orders: false, invoices,
  create_contact: {allowed: true, message: ''}
};
const found = {...none, contacts: contacts.slice(0, 1)};
const withOrders = {...found, contacts, records, orders: true};

function click(parameters, formInputs = {}) {
  const inputs = Object.entries(formInputs).map(([name, value]) => [name, {stringInputs: {value: [value]}}]);
  return {...event, commonEventObject: {parameters, formInputs: Object.fromEntries(inputs)}};
}

function payloadOf({requests}, index = 0) {
  return JSON.parse(requests[index].options.payload);
}

test('reads Gmail metadata only and forwards the parties with the Google ID token', () => {
  const run = setup({response: {...none, contacts}, replyTo: '"Doe, Jane" <JANE@example.test>'});
  const rendered = JSON.stringify(run.context.onGmailMessage(event));
  assert.match(rendered, /Choose the customer/);
  const [{url, options}] = run.requests;
  assert.equal(url, 'https://api.dcmobilenotary.net/api/billing/v1/gmail/context/');
  assert.ok(manifest.urlFetchWhitelist.some(prefix => url.startsWith(prefix)));
  assert.equal(options.headers.Authorization, 'Bearer mock-id-token');
  assert.equal(options.followRedirects, false);
  assert.deepEqual(payloadOf(run), {
    api_version: 'gm.v1', from: 'client@example.test', to: ['office@dcmn.test'], reply_to: 'jane@example.test',
    orders: false, query: ''
  });
  assert.equal(manifest.oauthScopes.filter(scope => scope.includes('/auth/gmail')).join(), [
    'https://www.googleapis.com/auth/gmail.addons.execute',
    'https://www.googleapis.com/auth/gmail.addons.current.message.metadata'
  ].join());
});

test('no invoice button until a customer is chosen', () => {
  const {context} = setup({response: withOrders});
  const rendered = JSON.stringify(context.onGmailMessage(event));
  assert.doesNotMatch(rendered, /record A|Record B|Create invoice|Invoice without an order|billing\/panel/);
});

test('selected contact sees its own linked record, with CRM text escaped', () => {
  const {context} = setup({response: withOrders});
  const rendered = JSON.stringify(context.chooseContact(click({contactId: 'a', orders: '1'})));
  assert.match(rendered, /&lt;record A&gt;/);
  assert.match(rendered, /Add service/);
  assert.match(rendered, /Create invoice.*module=Deals&id=1/);
  assert.match(rendered, /Create invoice.*Invoice without an order.*module=Contacts&id=a/);   // under the orders
  assert.doesNotMatch(rendered, /Record B/);
});

test('orders are loaded on click and every button carries the state', () => {
  const first = setup({response: found});
  const rendered = JSON.stringify(first.context.onGmailMessage(event));
  assert.match(rendered, /Create invoice.*Show orders/);   // both load the orders
  assert.doesNotMatch(rendered, /Invoice without an order|billing\/panel/);
  assert.match(rendered, /"setParameters",\{"contactId":"a","orders":"1"\}/);
  assert.doesNotMatch(rendered, /Zoho records/);

  const second = setup({response: {...found, orders: true}});
  const after = JSON.stringify(second.context.chooseContact(click({contactId: 'a', orders: '1', query: 'x@example.test'})));
  assert.match(after, /No matching records.*Invoice without an order/);
  assert.doesNotMatch(after, /Show orders|Create invoice/);
  assert.equal(payloadOf(second).orders, true);
  assert.equal(payloadOf(second).query, 'x@example.test');
});

test('closed orders come last, without a new service', () => {
  const closed = {id: '3', module: 'Deals', module_label: 'FBI', name: 'Old record', contact_id: 'a', closed: true,
    actionable: false, invoice_url: panel + '?module=Deals&id=3&from=gmail'};
  const {context} = setup({response: {...found, records: [closed, records[0]], orders: true}});
  const rendered = JSON.stringify(context.chooseContact(click({orders: '1'})));
  assert.match(rendered, /record A.*Closed orders.*Old record/);
  assert.equal(rendered.match(/Add service/g).length, 1);
  assert.equal(rendered.match(/Create invoice/g).length, 2);
});

test('only panel links of our host become buttons', () => {
  const foreign = 'https://api.dcmobilenotary.net.evil.example/billing/panel/';
  const {context} = setup({response: {
    ...found, contacts: [{...contacts[0], invoice_url: foreign}],
    records: [{...records[0], invoice_url: 'javascript:alert(1)'}], orders: true
  }});
  const rendered = JSON.stringify(context.onGmailMessage(event));
  assert.doesNotMatch(rendered, /evil|javascript|Create invoice|Invoice without an order/);
  assert.ok(manifest.addOns.common.openLinkUrlPrefixes.includes(panel));
});

test('off and paused are said once', () => {
  const off = {enabled: false, message: 'Square invoices are switched off.', pause_reason: ''};
  const bare = {...found, contacts: [{id: 'a', name: 'First customer'}], invoices: off};
  assert.match(JSON.stringify(setup({response: bare}).context.onGmailMessage(event)), /switched off/);
  const test = {enabled: true, message: 'Test mode', pause_reason: ''};
  const shown = setup({response: {...found, invoices: test}});
  assert.doesNotMatch(JSON.stringify(shown.context.onGmailMessage(event)), /Test mode/);
  const paused = {enabled: true, message: 'New invoices are paused: prices', pause_reason: 'prices'};
  const rendered = JSON.stringify(setup({response: {...found, invoices: paused}}).context.onGmailMessage(event));
  assert.match(rendered, /New invoices are paused: prices/);
  assert.match(rendered, /Create invoice/);
});

test('a client with orders and no contact sees the orders first, then the search', () => {
  const lead = {...records[0], name: 'Lead', contact_id: null};
  const rendered = JSON.stringify(
    setup({response: {...none, records: [lead], orders: true}}).context.onGmailMessage(event));
  assert.match(rendered, /No Zoho contact is linked to these orders.*Lead.*Create invoice.*Find by email/);
  assert.match(rendered, /Create Zoho contact/);
  assert.doesNotMatch(rendered, /matches client@example.test|Show orders/);
});

test('orders that could not be read are not called missing, and can be loaded again', () => {
  const rendered = JSON.stringify(
    setup({response: {...none, orders: true, partial: true}}).context.onGmailMessage(event));
  assert.match(rendered, /could not be loaded.*No Zoho contact matches client@example.test.*Show orders/);
  assert.doesNotMatch(rendered, /active order/);
});

test('a chat lead is called a lead and can only be opened', () => {
  const lead = {id: '7', module: 'Leads', module_label: 'Leads', name: 'Jane', contact_id: null, actionable: false,
    record_url: 'https://crm.zoho.com/crm/org1/tab/Leads/7'};
  const rendered = JSON.stringify(
    setup({response: {...none, records: [lead], orders: true}}).context.onGmailMessage(event));
  assert.match(rendered, /is a lead in Zoho, with no contact and no active order.*Leads · Jane.*Open in Zoho/);
  assert.match(rendered, /Create Zoho contact/);
  assert.doesNotMatch(rendered, /Create invoice|Add service|linked to these orders/);
});

test('says that there is no order either once the orders were searched', () => {
  const rendered = JSON.stringify(setup({response: {...none, orders: true}}).context.onGmailMessage(event));
  assert.match(rendered, /No Zoho contact or active order matches client@example.test.*Find by email/);
  assert.doesNotMatch(rendered, /No matching records|Show orders/);
});

test('no match offers a search and a new contact from the sender', () => {
  const {context} = setup({sender: '"Doe, Jane Q." <Client@example.test>', response: none});
  const rendered = JSON.stringify(context.onGmailMessage(event));
  assert.match(rendered, /No Zoho contact matches client@example.test/);
  assert.match(rendered, /Find by email or Zoho link/);
  assert.match(rendered, /"setParameters",\{"email":"client@example.test","name":"Doe, Jane Q."\}/);
  const card = JSON.stringify(context.confirmNewClient(click({email: 'client@example.test', name: 'Doe, Jane Q.'})));
  assert.match(card, /"setValue","Jane Q."/);
  assert.match(card, /"setValue","Doe"/);
  assert.match(card, /"setValue","client@example.test"/);
  assert.match(card, /pushCard/);
});

test('the name belongs to the party the server picked', () => {
  const own = {sender: 'Vlad <me@dcmn.test>', to: 'Jane Roe <jane@example.test>, "Office, DC" <office@dcmn.test>'};
  const {context} = setup({...own, response: {...none, sender: 'jane@example.test'}});
  assert.match(JSON.stringify(context.onGmailMessage(event)), /"email":"jane@example.test","name":"Jane Roe"/);
});

test('an own reply or a no-reply sender gets the search without a new contact', () => {
  const answer = {...none, sender: null, create_contact: {allowed: false, message: ''}};
  for (const sender of ['Vlad <me@dcmn.test>', 'noreply@example.test']) {
    const rendered = JSON.stringify(setup({sender, response: answer}).context.onGmailMessage(event));
    assert.match(rendered, /The sender is not a client address/);
    assert.match(rendered, /Find by email or Zoho link/);
    assert.doesNotMatch(rendered, /Create Zoho contact|Show orders/);
  }
});

test('a refused new contact says why', () => {
  const message = 'Test mode: a Zoho contact can not be created now.';
  const {context} = setup({response: {...none, create_contact: {allowed: false, message}}});
  const rendered = JSON.stringify(context.onGmailMessage(event));
  assert.match(rendered, /contact can not be created now/);
  assert.doesNotMatch(rendered, /Create Zoho contact/);
});

test('a manual search sends the query', () => {
  const run = setup({response: found});
  run.context.findClient(click({}, {query: ' https://crm.zoho.com/crm/tab/Contacts/123456 '}));
  assert.equal(payloadOf(run).query, 'https://crm.zoho.com/crm/tab/Contacts/123456');
  const empty = setup();
  assert.match(JSON.stringify(empty.context.findClient(click({}, {query: ' '}))), /Enter an email/);
  assert.equal(empty.requests.length, 0);
  const bad = setup({status: 400, response: {ok: false, message: 'Enter an email address or a Zoho record link.'}});
  const refused = JSON.stringify(bad.context.findClient(click({}, {query: 'jane'})));
  assert.match(refused, /setNotification.*Zoho record link/);
  assert.doesNotMatch(refused, /updateCard/);   // the search field stays
});

test('a button whose call fails keeps its card and says why', () => {
  for (const [status, text] of [[429, /Too many/], [503, /Zoho is not answering/], [403, /does not have access/]]) {
    const run = setup({status, response: {ok: false, message: status === 403 ? '' : text.source.replace(/\\/g, '')}});
    const rendered = JSON.stringify(run.context.chooseContact(click({contactId: 'a', orders: '1'})));
    assert.match(rendered, /setNotification/);
    assert.match(rendered, text);
    assert.doesNotMatch(rendered, /updateCard/);
  }
  const ok = JSON.stringify(setup({response: withOrders}).context.chooseContact(click({contactId: 'a', orders: '1'})));
  assert.match(ok, /updateCard/);
});

// Google refuses a whole card when one of its buttons has no action, or two.
function textButtons(node, found = []) {
  if (Array.isArray(node)) {
    node.forEach(item => textButtons(item, found));
  } else if (node && typeof node === 'object') {
    if (node.kind === 'newTextButton') {
      found.push(node);
    }
    Object.values(node).forEach(value => textButtons(value, found));
  }
  return found;
}

test('every button has exactly one action', () => {
  const form = {first_name: 'Jane', last_name: 'Roe', email: 'jane@example.test'};
  const contact = {id: 'c', name: 'Jane Roe', record_url: 'https://crm.zoho.com/crm/org1/tab/Contacts/c'};
  const cards = [
    setup({response: {...none, create_order: createOrder}}).context.onGmailMessage(event),
    setup().context.newOrder(click(newClient)),
    ...['created', 'exists', 'decide', 'running'].map(state => setup({response: made(state)})
      .context.createOrder(click({messageId: 'message'}, orderForm))),
    setup({response: withOrders}).context.onGmailMessage(event),
    setup({response: withOrders}).context.chooseContact(click({contactId: 'a', orders: '1'})),
    setup({response: found}).context.onGmailMessage(event),
    setup({response: none}).context.onGmailMessage(event),
    setup({response: none}).context.confirmNewClient(click({email: 'client@example.test', name: 'Jane Roe'})),
    setup({response: {ok: true, created: true, contact, invoice_url: panel + '?module=Contacts&id=c'}})
      .context.createClient(click({}, form)),
    setup({response: {...found, records: Array.from({length: 20}, (_, i) => ({...records[0], id: String(i)})),
      orders: true}}).context.chooseContact(click({contactId: 'a', orders: '1', recordPage: '0'}))
  ];
  let count = 0;
  for (const card of cards) {
    for (const button of textButtons(JSON.parse(JSON.stringify(card)))) {
      const actions = button.calls.filter(([method]) => ['setOnClickAction', 'setOpenLink'].includes(method));
      assert.equal(actions.length, 1, JSON.stringify(button.calls));
      count += 1;
    }
  }
  assert.ok(count > 10);
});

test('the new contact is sent as typed and opens nothing by itself', () => {
  const form = {first_name: ' Jane ', last_name: 'Roe', email: 'jane@example.test'};
  const contact = {id: 'c', name: 'Jane Roe', record_url: 'https://crm.zoho.com/crm/org1/tab/Contacts/c'};
  const run = setup({response: {ok: true, created: true, contact, invoice_url: panel + '?module=Contacts&id=c'}});
  const rendered = JSON.stringify(run.context.createClient(click({}, form)));
  assert.equal(run.requests[0].url, 'https://api.dcmobilenotary.net/api/billing/v1/gmail/contact/');
  assert.deepEqual(payloadOf(run), {email: 'jane@example.test', first_name: 'Jane', last_name: 'Roe'});
  assert.match(rendered, /The contact is created/);
  assert.match(rendered, /Invoice without an order/);

  const refused = setup({status: 409, response: {ok: false, message: 'This is not a client address.'}});
  assert.match(JSON.stringify(refused.context.createClient(click({}, form))), /not a client address/);
  const empty = setup();
  assert.match(JSON.stringify(empty.context.createClient(click({}, {...form, last_name: ''}))), /last name/);
  assert.equal(empty.requests.length, 0);
});

test('names and addresses are parsed, and an unreadable header gives none', () => {
  const {context} = setup();
  const parse = header => JSON.parse(JSON.stringify(context.addresses_(header)));
  assert.deepEqual(parse('a@example.test'), [{email: 'a@example.test', name: ''}]);
  assert.deepEqual(parse('"Roe, \\"J\\"" <J@example.test>, b@example.test'), [
    {email: 'j@example.test', name: 'Roe, "J"'}, {email: 'b@example.test', name: ''}
  ]);
  for (const header of ['', null, 'invalid sender', 'undisclosed-recipients:;', 'a@example.test, nonsense']) {
    assert.deepEqual(parse(header), []);
  }
  const split = name => JSON.parse(JSON.stringify(context.splitName_(name)));
  assert.deepEqual(split('Jane Doe Smith'), {first: 'Jane', last: 'Doe Smith'});
  assert.deepEqual(split('Doe, Jane'), {first: 'Jane', last: 'Doe'});
  assert.deepEqual(split('Jane'), {first: '', last: 'Jane'});
  assert.deepEqual(split('jane@example.test'), {first: '', last: ''});
});

test('an unreadable sender or header never guesses a client', () => {
  const unreadable = setup({sender: 'invalid sender', response: {...none, sender: null}});
  assert.match(JSON.stringify(unreadable.context.onGmailMessage(event)), /not a client address/);
  assert.equal(payloadOf(unreadable).from, '');
  const several = setup({sender: 'a@example.test, b@example.test', response: {...none, sender: null}});
  several.context.onGmailMessage(event);
  assert.equal(payloadOf(several).from, '');
  const noAccess = setup({to: null, response: found});
  noAccess.context.onGmailMessage(event);
  assert.deepEqual(payloadOf(noAccess).to, []);
  const many = setup({to: Array.from({length: 21}, (_, i) => `p${i}@example.test`).join(', '), response: found});
  many.context.onGmailMessage(event);
  assert.deepEqual(payloadOf(many).to, []);
});

test('refusals and outages have their own sentences', () => {
  for (const [status, text] of [[401, /does not have access/], [403, /does not have access/],
    [404, /currently disabled/], [500, /Could not load Zoho records/]]) {
    assert.match(JSON.stringify(setup({status}).context.onGmailMessage(event)), text);
  }
  const down = setup({status: 503, response: {ok: false, message: 'Zoho is not answering.'}});
  assert.match(JSON.stringify(down.context.onGmailMessage(event)), /Zoho is not answering/);
});

test('records from all modules remain reachable with a short card per page', () => {
  const manyRecords = Array.from({length: 20}, (_, index) => ({
    ...records[0], id: String(index + 1), name: 'Record ' + String(index + 1).padStart(2, '0')
  }));
  const {context} = setup({response: {...found, records: manyRecords, orders: true}});
  const first = JSON.stringify(context.chooseContact(click({orders: '1'})));
  const next = JSON.stringify(context.chooseContact(click({contactId: 'a', orders: '1', recordPage: '1'})));
  assert.match(first, /Records 1–15 of 20/);
  assert.doesNotMatch(first, /Record 20/);
  assert.match(next, /Record 20/);
  assert.doesNotMatch(next, /Record 01/);
});

test('opens only a panel URL from the approved host', () => {
  const service = click({module: 'Deals', id: '1'});
  const good = setup({response: {ok: true, url: 'https://api.dcmobilenotary.net/crm/panel/?t=test-token'}});
  assert.match(JSON.stringify(good.context.openServicePanel(service)), /OVERLAY/);
  assert.deepEqual(JSON.parse(good.requests[0].options.payload), {
    action: 'add_service', source: {module: 'Deals', id: '1'}
  });
  const bad = setup({response: {ok: true, url: 'https://elsewhere.example/panel/'}});
  assert.match(JSON.stringify(bad.context.openServicePanel(service)), /panel is unavailable/);
});

test('an appointment button for an order and for the contact, with our own link only', () => {
  const book = {appointment_url: booking + '?module=Deals&id=1&from=gmail'};
  const direct = {appointment_url: booking + '?module=Contacts&id=a&from=gmail'};
  const response = {...withOrders, contacts: [{...contacts[0], ...direct}], records: [{...records[0], ...book}]};
  const rendered = JSON.stringify(setup({response}).context.chooseContact(click({orders: '1'})));
  assert.match(rendered, /"Book appointment"/);
  assert.match(rendered, /"Appointment without an order"/);
  assert.ok(rendered.includes(book.appointment_url));
  const foreign = {...response, contacts: [{...contacts[0], appointment_url: 'https://evil.test/booking/panel/'}],
    records: [{...records[0], appointment_url: panel + '?module=Deals&id=1'}]};
  const refused = JSON.stringify(setup({response: foreign}).context.chooseContact(click({orders: '1'})));
  assert.doesNotMatch(refused, /[Aa]ppointment/);
});

const services = [{key: 'apostille', label: 'Apostille'}, {key: 'fbi', label: 'FBI (goes to Apostille)'}];
const createOrder = {allowed: true, email: 'client@example.test', services};
const newClient = {email: 'client@example.test', name: 'Doe, Jane', services: JSON.stringify(services)};
const orderForm = {service: 'apostille', first_name: 'Jane', last_name: 'Doe', email: 'client@example.test',
  phone: ' 202-555-0123 ', comment: 'Email subject: Birth certificate'};
const order = {id: '9', module: 'Apostille_Services', module_label: 'Apostille Services', name: 'Jane Doe',
  stage: 'New', record_url: 'https://crm.zoho.com/crm/org1/tab/CustomModule2/9', actionable: true,
  invoice_url: panel + '?module=Apostille_Services&id=9&from=gmail',
  appointment_url: booking + '?module=Apostille_Services&id=9&from=gmail'};

function made(state) {
  return {ok: true, state, message: 'What happened.', orders: state === 'running' ? [] : [order],
    after: state === 'exists' ? '9' : ''};
}

function parametersOf(card, label) {
  const button = textButtons(JSON.parse(JSON.stringify(card))).find(({calls}) =>
    calls.some(([method, text]) => method === 'setText' && text === label));
  const action = button.calls.find(([method]) => method === 'setOnClickAction')[1];
  return Object.fromEntries(action.calls.map(([method, value]) => [method, value]));
}

test('a new order is offered for the client of the card', () => {
  const unknown = setup({sender: '"Doe, Jane" <client@example.test>', response: {...none, create_order: createOrder}});
  const fresh = parametersOf(unknown.context.onGmailMessage(event), 'Create Zoho Order');
  assert.deepEqual(fresh, {setFunctionName: 'newOrder', setParameters: newClient});

  const known = setup({response: {...found, create_order: createOrder}}).context.onGmailMessage(event);
  assert.deepEqual(parametersOf(known, 'Create Zoho Order').setParameters, {
    email: 'client@example.test', name: 'Example Customer', contactId: 'a', contactName: 'First customer',
    services: JSON.stringify(services)
  });

  const byHand = {...none, create_order: {...createOrder, email: 'other@example.test'}};     // not the sender's name
  const searched = setup({response: byHand}).context.findClient(click({}, {query: 'other@example.test'}));
  assert.deepEqual(parametersOf(searched, 'Create Zoho Order').setParameters, {
    email: 'other@example.test', services: JSON.stringify(services), query: 'other@example.test'
  });
});

test('no order is offered while the client is not clear or orders are off', () => {
  for (const response of [
    none,                                                                       // a server without orders
    {...none, create_order: {...createOrder, allowed: false}},
    {...none, sender: null, create_order: {...createOrder, email: ''}},
    {...withOrders, create_order: createOrder}                                  // two contacts, none chosen
  ]) {
    assert.doesNotMatch(JSON.stringify(setup({response}).context.onGmailMessage(event)), /Create Zoho Order/);
  }
});

test('the form of a new order is filled from the email', () => {
  const card = JSON.stringify(setup().context.newOrder(click(newClient)));
  assert.match(card, /pushCard/);
  assert.match(card, /"addItem","Choose a service","",true.*"addItem","FBI \(goes to Apostille\)","fbi",false/);
  assert.match(card, /"setValue","Jane".*"setValue","Doe".*"setValue","client@example.test"/);
  assert.match(card, /"setValue","Email subject: Birth certificate"/);
  assert.match(card, /"setParameters",\{"messageId":"message"\}/);

  const known = JSON.stringify(setup().context.newOrder(click({...newClient, contactId: 'a', contactName: 'A <b>'})));
  assert.match(known, /Client: A &lt;b&gt;/);
  assert.doesNotMatch(known, /First name|Last name/);
  assert.match(known, /"setParameters",\{"contactId":"a","messageId":"message"\}/);
});

test('the order is sent as typed and shows what to do next', () => {
  const run = setup({response: made('created')});
  const card = JSON.stringify(run.context.createOrder(click({messageId: 'message'}, orderForm)));
  assert.equal(run.requests[0].url, 'https://api.dcmobilenotary.net/api/billing/v1/gmail/order/');
  assert.deepEqual(payloadOf(run), {
    api_version: 'gm.v1', message_id: 'message', service: 'apostille', contact_id: '', first_name: 'Jane',
    last_name: 'Doe', email: 'client@example.test', phone: '202-555-0123', comment: 'Email subject: Birth certificate'
  });
  assert.match(card, /What happened.*Apostille Services · Jane Doe · New.*Open in Zoho.*Add service/);
  assert.match(card, /Create invoice.*Book appointment/);
  assert.doesNotMatch(card, /anyway|Check again|Back to the client/);
});

test('an order that is there already is shown, and one more is made only on a second yes', () => {
  for (const [state, after] of [['decide', ''], ['exists', '9']]) {
    const first = setup({response: made(state)});
    const card = first.context.createOrder(click({messageId: 'message', contactId: 'a'}, orderForm));
    assert.match(JSON.stringify(card), /Jane Doe.*Create a new order anyway.*Back to the client/);
    const {setFunctionName, setParameters} = parametersOf(card, 'Create a new order anyway');
    assert.equal(setFunctionName, 'createOrder');
    const second = setup({response: made('created')});
    second.context.createOrder(click(setParameters));
    assert.deepEqual(payloadOf(second), {...payloadOf(first), check: false, create_new: true, after});
  }
});

test('a slow order is asked for again with the same answers', () => {
  const first = setup({response: made('running')});
  const card = first.context.createOrder(click({messageId: 'message'}, orderForm));
  const second = setup({response: made('created')});
  second.context.createOrder(click(parametersOf(card, 'Check again').setParameters));
  assert.deepEqual(payloadOf(second), {...payloadOf(first), check: true});
});

test('an order that waits for another one is asked for again as a new one', () => {
  const first = setup({response: made('busy')});
  const card = first.context.createOrder(click({messageId: 'message'}, orderForm));
  const second = setup({response: made('created')});
  second.context.createOrder(click(parametersOf(card, 'Check again').setParameters));
  assert.deepEqual(payloadOf(second), {...payloadOf(first), check: false});
});

test('the way back leads to the client the order was for', () => {
  const query = 'other@example.test';
  const form = setup().context.newOrder(click({...newClient, contactId: 'b', query}));
  const {setParameters} = parametersOf(form, 'Create order');
  assert.deepEqual(setParameters, {contactId: 'b', messageId: 'message', query});
  const slow = setup({response: made('running')}).context.createOrder(click(setParameters, orderForm));
  const asked = setup({response: made('decide')})
    .context.createOrder(click(parametersOf(slow, 'Check again').setParameters));
  for (const card of [slow, asked]) {
    assert.deepEqual(parametersOf(card, 'Back to the client'), {
      setFunctionName: 'chooseContact', setParameters: {contactId: 'b', query, orders: '1'}
    });
  }
});

test('nothing the manager typed is cut without a word', () => {
  const comment = 'x'.repeat(1499) + '😀 the deadline is Friday';
  const run = setup({response: made('created')});
  run.context.createOrder(click({messageId: 'message'}, {...orderForm, comment}));
  assert.equal(payloadOf(run).comment, comment);      // the server says when it is too long
});

test('a form that is not complete, or a refusal, keeps the form', () => {
  for (const [changes, text] of [[{service: ''}, /Choose a service/], [{last_name: ''}, /last name/],
    [{email: ''}, /email/]]) {
    const run = setup();
    const form = {...orderForm, ...changes};
    assert.match(JSON.stringify(run.context.createOrder(click({messageId: 'message'}, form))), text);
    assert.equal(run.requests.length, 0);
  }
  const run = setup({status: 409, response: {ok: false, message: 'This is not a client address.'}});
  const refused = JSON.stringify(run.context.createOrder(click({messageId: 'message'}, orderForm)));
  assert.match(refused, /setNotification.*not a client address/);
  assert.doesNotMatch(refused, /updateCard/);
});
