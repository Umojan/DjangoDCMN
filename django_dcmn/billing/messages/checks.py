"""Hints of square_check and square_setup (DESIGN §8; package F). Never a token, a key, an email or a name."""

ENV_MISSING = '{name} is empty. Set it on both Railway services (Django and Django Celery).'
ENV_PRESENT = 'environment {environment}; present: {names}'
ENVIRONMENT_BAD = 'SQUARE_ENVIRONMENT must be sandbox or production.'
FAKE = 'The fake Square needs no access.'
URL_BAD = 'SQUARE_WEBHOOK_URL must be https and end with {path}, without a query.'

MODE = 'reason: {reason}'
WORKER_OFF = 'Invoices are off, so the worker publishes no flags.'
WORKER_SAME = 'Django and Celery have the same settings.'
WORKER_DIFFERENT = 'Celery has other settings than Django, or its tick has not run for 5 minutes. Nothing can be sent.'

NOT_CONNECTED = 'Square was not asked: {code}.'
NO_ACCESS = 'Square was not asked: the token is refused.'
SQUARE_ERROR = 'Square call {op} failed.'
CIRCUIT = 'Too many Square errors in the last minutes. Run it again in a minute.'
TOKEN_OK = 'merchant …{merchant}; {expiry}'
TOKEN_NO_EXPIRY = 'does not expire'
TOKEN_EXPIRES = 'expires {day}'
TOKEN_REFUSED = 'Square refused SQUARE_ACCESS_TOKEN.'
TOKEN_SCOPES = 'The token lacks: {scopes}.'
WRONG_ENVIRONMENT = ('wrong environment? SQUARE_ENVIRONMENT is {environment}; a sandbox token does not work in '
                     'production.')
ENVIRONMENT_OK = 'The token works on {environment}.'
VERSION_OK = 'Square answers with {version}.'
VERSION_BAD = 'Square answers with {got}, our code was tested with {version}.'

LOCATIONS_OK = '{count} location(s) can invoice.'
LOCATION_MISSING = '{id} is not a location of this account.'
LOCATION_BAD = '{id} is {status}, {currency}, {country}; it must be ACTIVE, USD, US.'
LOCATION_NO_CARDS = '{id} has no CREDIT_CARD_PROCESSING.'
READS_OK = 'customers, invoices, orders and refunds can be read.'
CALCULATE_OK = 'Square calculates $1.00 like we do. Nothing was created.'
CALCULATE_BAD = 'Square calculated {cents} cents for a $1.00 line.'

WEBHOOK_OK = 'Subscription …{id}: {count} events, version {version}.'
WEBHOOK_NONE = 'No enabled subscription has our URL. Run square_setup.'
WEBHOOK_TWO = 'Two enabled subscriptions have our URL, so signatures break. Disable one.'
WEBHOOK_EVENTS = 'The subscription lacks: {events}. Run square_setup.'
WEBHOOK_VERSION = 'The subscription uses version {got}, our code {version}. Run square_setup.'
TEST_SKIPPED = 'Only with --webhook-test.'
TEST_OK = 'The test event arrived.'
TEST_REFUSED = 'Our endpoint answered {status} to the test event. Check the URL and the signature key.'
TEST_LOST = 'The test event did not arrive in {seconds} s.'

SIGNATURE_OK = 'A signature made with the key is accepted.'
SIGNATURE_NONE = 'SQUARE_WEBHOOK_SIGNATURE_KEY or SQUARE_WEBHOOK_URL is empty, so every webhook gets 503.'
SIGNATURE_BAD = 'A signature made with the key is not accepted.'
PLAN = 'NOT CHECKABLE BY API. We use only deposit and balance, which need no plan.'

ZOHO_OK = 'The {count} Square fields are known.'
ZOHO_MISSING = '{module}: {fields}'
ZOHO_UNKNOWN = '{module}: no metadata yet. Run crm.tasks.refresh_zoho_schema.'
ZOHO_DEMO = 'Demo records, no Zoho.'

TABLES_MISSING = 'Run migrate: {tables}.'
BEAT_OK = 'Celery beat runs.'
BEAT_STALE = 'No fresh heartbeat of Celery beat. Check the Railway service.'
EVENTS_OK = 'No webhook event waits.'
EVENTS_STUCK = '{count} webhook event(s) wait longer than 10 minutes.'
EVENTS_STORED = '{count} webhook event(s) are stored and run when INVOICES_ENABLED is on.'
EVENTS_DEAD = '{count} event(s) are dead. Run billing_replay --dead.'
STAGES = 'invoices by stage: {counts}'
NO_STAGES = 'none'

PRICES = '{offered} offered, {approved} approved, {unapproved} not approved, {expired} expired.'

# square_setup
SETUP_CREATE = 'A subscription will be created: {url}, {count} events, version {version}.'
SETUP_UPDATE = 'Subscription …{id} will be changed: {fields}.'
SETUP_NOTHING = 'Subscription …{id} is as it should be.'
SETUP_PLAN = 'Plan only. Nothing was changed. Run with --apply --confirm {environment}.'
SETUP_READY = ('Subscription …{id} is ready. The owner copies the signature key from the Developer Console to '
               'Railway.')
SETUP_DISABLED = 'Subscription …{id} is disabled.'
SETUP_NONE_ENABLED = 'We have no enabled subscription. Nothing was changed.'
SETUP_CONFIRM = 'Refused: --confirm must be {environment}. Nothing was changed.'
SETUP_FOREIGN = ('Another enabled subscription (…{id}) has our URL, and two break the signatures. '
                 'It is not ours, so it is not touched: disable it in the Developer Console. Nothing was changed.')
SETUP_SEVERAL = ('More than one subscription has our name. Delete the old one in the Developer Console. '
                 'Nothing was changed.')
SETUP_UNKNOWN = 'Square did not answer ({code}). Run the plan again before another try.'
SETUP_FAILED = 'Square refused ({code}). Nothing was changed.'
