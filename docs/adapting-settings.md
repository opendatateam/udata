# Adapting settings

You can specify a configuration file by exporting the `UDATA_SETTINGS` environment variable.

```shell
export UDATA_SETTINGS=/path/to/my/udata.cfg
```

The configuration file is simply a Python file declaring variables.

udata uses a few Flask extensions and therefore provides all available options for these extensions.
Most of the time, it tries to provide sane defaults.

## Flask and global behavior options

### DEBUG

**default**: `False`

A boolean specifying the debug mode.

### SEND_MAIL

**default**: `True`

A boolean specifying if the emails should actually be sent.

### DEFAULT_LANGUAGE

**default**: `'en'`

The default fallback language when no language prefix is provided in URLs.

### SECRET_KEY

A secret key used as salt for cryptographic parts.
**You must specify your own secure key and use the same in all your instances**.

### API_TOKEN_SECRET

A secret key used for HMAC-SHA256 hashing of API tokens, OAuth2 tokens and OAuth2 client secrets.
**You must specify your own secure key, different from `SECRET_KEY`**.
The app refuses to start without it. Changing it voids all of them: every API token, every
OAuth2 token, and every OAuth2 client with a secret, which then has to be created again.

### SITE_ID

**default**: `'default'`

The site identifier. It is used to attached some database configuration, metrics...

### ALLOWED_RESOURCES_EXTENSIONS

**default**: see `ALLOWED_RESOURCES_EXTENSIONS` in [`udata/settings.py`](https://github.com/opendatateam/udata/blob/main/udata/settings.py)

This is the allowed resources extensions list that user can upload.
The list effectively allowed by a running instance is returned by `GET /api/1/datasets/extensions/`.

### PREVIEW_MODE

**default**: `'iframe'`

Define the resources preview mode. Can be one of:
- `'iframe'`: preview are displayed into an iframe modal
- `'page'`: preview is displayed into a new page

If you want to disable preview, set `PREVIEW_MODE` to `None`

### ARCHIVE_COMMENT_USER_ID

**default**: `None`

The id of an existing user which will post a comment when a dataset is archived.

### ARCHIVE_COMMENT_TITLE

**default**: `_('This dataset has been archived')`

The title of the comment optionally posted when a dataset is archived.
NB: the content of the comment is located in `udata/templates/comments/dataset_archived.txt`.


### SCHEMA_CATALOG_URL

**default** : `None`

The URL to a schema catalog, listing schemas resources can conform to. The URL should be a JSON endpoint, returning a schema catalog. Example: https://schema.data.gouv.fr/schemas/schemas.json

NB: this is used by the `datasets/schemas` API to fill the `schema` field of a `Resource`.

## URLs validation

### URLS_ALLOW_PRIVATE

**default**: `False`

Whether or not to allow private URLs (private IPs...) submission

### URLS_ALLOW_LOCAL

**default**: `False`

Whether or not to allow local URLs (localhost...) submission.
When developing you might need to set this to `True`.

### URLS_RESOLVE_HOSTNAME

**default**: `True`

Whether or not to resolve hostname to in URI validation to check private or local IP.
⚠ It may impact performances when validating URIs. Be sure to use DNS caching (ex with `dnsmasq` caching).

### URLS_ALLOW_CREDENTIALS

**default**: `True`

Whether or not to allow credentials in URLs submission.

### URLS_ALLOWED_SCHEMES

**default**: `('http', 'https', 'ftp', 'ftps')`

List of allowed URL schemes.

### URLS_ALLOWED_TLDS

**default**: All IANA registered TLDs

List of allowed TLDs.
When using udata on an intranet, you might want to add your own custom TLDs:

```python
from udata.settings import Defaults

URLS_ALLOWED_TLDS = Defaults.URLS_ALLOWED_TLDS + set(["custom", "company"])
```

### EXPORT_CSV_MODELS

**default**: `('dataset', 'resource', 'discussion', 'organization', 'reuse', 'dataservice', 'tag', 'harvest')`

List models that will be exported to CSV by the job `export-csv`.
You can disable the feature by setting this to an empty list.

### EXPORT_CSV_DATASET_ID

**default**: `None`

The id of a dataset that should be created before running the `export-csv` job and will hold the CSV exports.

## Search configuration

### SEARCH_AUTOCOMPLETE_ENABLED

**default**: `True`

Enables the search autocomplete on frontend if set to `True`, disables otherwise.

### SEARCH_AUTOCOMPLETE_DEBOUNCE

**default**: `200`

### ELASTICSEARCH_URL

**default**: None

The Elasticsearch URL to use for search.
If not specified, mongo full text search is used as a fallback.

Ex:
```python
ELASTICSEARCH_URL = "http://localhost:9200"
```

`udata init` creates the Elasticsearch indices. On an instance initialized before setting
`ELASTICSEARCH_URL`, create them with:
```shell
udata search init-es
```

### ELASTICSEARCH_INDEX_BASENAME

**default**: `None` (no prefix)

Optional prefix for Elasticsearch index names. When set, each model gets its own index named `{ELASTICSEARCH_INDEX_BASENAME}-{model}` (e.g. `udata-dataset`, `udata-organization`). When `None` or empty, index names match model names directly (e.g. `dataset`, `organization`).

## Harvesting configuration

### HARVEST_PREVIEW_MAX_ITEMS

**default**: `20`

The number of items to fetch while previewing an harvest source

### HARVEST_MAX_ITEMS

**default**: `None`

The max number of items to fetch when harvesting (development setting)

### HARVEST_DEFAULT_SCHEDULE

**default**: `0 0 * * *`

A cron expression used as default harvester schedule when validating harvesters.

### HARVEST_JOBS_RETENTION_DAYS

**default**: `365`

The number of days of harvest jobs to keep (ie. number of days of history kept)

## Mongoengine/Flask-Mongoengine options

### MONGODB_HOST

**default**: `'mongodb://localhost:27017/udata'`

The mongodb database used by udata.
During tests, the test database will use the same name suffixed by `-test`

See [the official Flask-MongoEngine documentation][flask-mongoengine-doc]
for more details.

Authentication is also supported in the URL:

```python
MONGODB_HOST = "mongodb://<user>:<password>@<host>:<port>/<database>"
```

### MONGODB_HOST_TEST

**default**: same as `MONGODB_HOST` with a `-test` suffix on the collection

An optional alternative mongo database used for testing.

## Celery options

By default, udata uses Redis as the Celery backend. Celery beat runs enabled
jobs stored in MongoDB. Use the [udata job commands](administrative-tasks.md#manage-jobs)
to manage schedules.

The defaults are:

```python
CELERY_BROKER_URL = "redis://localhost:6379"
CELERY_BROKER_TRANSPORT_OPTIONS = {
    "fanout_prefix": True,
    "fanout_patterns": True,
}
CELERY_RESULT_BACKEND = "redis://localhost:6379"
CELERY_ACCEPT_CONTENT = ["pickle", "json"]
CELERY_WORKER_HIJACK_ROOT_LOGGER = False
CELERY_BEAT_SCHEDULER = "udata.core.jobs.scheduler.Scheduler"
```

Authentication is supported on Redis:

```python
CELERY_RESULT_BACKEND = "redis://u:<password>@<host>:<port>"
CELERY_BROKER_URL = "redis://u:<password>@<host>:<port>"
```

You can see the full list of Celery options in the [Celery official documentation][celery-doc].

**Note** Celery parameters changed in udata 1.2 because Celery has been upgraded to 4.1.0.
(You can get the change map [here][celery-conf-map]).
udata expect Celery parameters to be upper case and prefixed by `CELERY_` in your `udata.cfg`
and they will be automatically transformed for Celery 4.x:
Example:
 - Celery 3.x expected `BROKER_URL` and Celery 4.x expects `broker_url` so you need to change `BROKER_URL` to `CELERY_BROKER_URL` in your settings
 - Celery 3.X expected `CELERY_RESULT_BACKEND` and Celery 4.x expects `result_backend` so you can leave `CELERY_RESULT_BACKEND`

## Flask-Mail options

You can see the full configuration option list in
[the official Flask-Mail documentation][flask-mail-doc].

### MAIL_DEFAULT_SENDER

**default**: `'webmaster@udata'`

The default identity used for outgoing mails.

## Authlib options

udata uses Authlib to provide OAuth2 on the API.
The full option list is available in
[the official Authlib documentation][authlib-doc]

### OAUTH2_TOKEN_EXPIRES_IN

**default**:
```python
{
    "authorization_code": 30 * 24 * HOUR,
    "refresh_token": 30 * 24 * HOUR,
    "client_credentials": 30 * 24 * HOUR,
}
```

The OAuth2 access token duration, per grant type. A grant type missing from this dict falls
back to Authlib's own defaults: 10 days for `authorization_code`, `password` and
`client_credentials`, one hour for anything else, `refresh_token` included.

### OAUTH2_REFRESH_TOKEN_EXPIRES_IN

**default**: `30 * 24 * HOUR`

How long, in seconds, a refresh token stays usable once the access token it came with has
expired. With the default values, an application can refresh a token up to 60 days after it was
issued.

## Flask-Security options

### SECURITY_PASSWORD_LENGTH_MIN

**default**: `8`

The minimum required password length.

### SECURITY_PASSWORD_REQUIREMENTS_LOWERCASE

**default**: `True`

If set to `True`, the new passwords will need to contain at least one lowercase character.

### SECURITY_PASSWORD_REQUIREMENTS_DIGITS

**default**: `True`

If set to `True`, the new passwords will need to contain at least one digit.

### SECURITY_PASSWORD_REQUIREMENTS_UPPERCASE

**default**: `True`

If set to `True`, the new passwords will need to contain at least one uppercase character.

### SECURITY_PASSWORD_REQUIREMENTS_SYMBOLS

**default**: `False`

If set to `True`, the new passwords will need to contain at least one symbol.

## Inactive users deletion options

### YEARS_OF_INACTIVITY_BEFORE_DELETION

**default**: `None`

Set this setting to an int value to activate inactive users account notification and deletion.
It will filter on users with an account inactive for longer than this number of years.

#### DAYS_BEFORE_ACCOUNT_INACTIVITY_NOTIFY_DELAY

**default**: 30

The delay of days between inactive user notification and its account deletion.

### MAX_NUMBER_OF_USER_INACTIVITY_NOTIFICATIONS

**default**: 200

The maximal number of notifications to send per `notify-inactive-users` job.
If activating `YEARS_OF_INACTIVITY_BEFORE_DELETION`, you can slowly increase this configuration
batch after batch. The limitation is made to prevent sending too many mail notifications at once
resulting in your mail domain being flagged as spam.

## Flask-Cache options

udata uses Flask-Cache to handle cache and use Redis by default.
You can see the full options list in
[the official Flask-Cache documentation][flask-cache-doc]

### CACHE_TYPE

**default**: `'flask_caching.backends.RedisCache'`

The cache type, which can be adjusted to your needs (_ex:_ `flask_caching.backends.NullCache`, `flask_caching.backends.MemcachedCache`)

### CACHE_KEY_PREFIX

**default**: `'udata-cache'`

A prefix used for cache keys to avoid conflicts with other middleware.
It also allows you to use the same backend with different instances.

## Flask-FS options

udata use Flask-FS as storage abstraction.

## Avatars/identicon configuration

Theses settings allow you to customize avatar rendering.
If defined to anything else than a falsy value, theses settings take precedence over the theme configuration and the default values.

### AVATAR_INTERNAL_SIZE

**default**: `7`

Number of blocks (the matrix size) used by the internal provider.

*E.g.*: `7` will render avatars on a 7x7 matrix

### AVATAR_INTERNAL_FOREGROUND

**default**: `['rgb(45,79,255)', 'rgb(254,180,44)', 'rgb(226,121,234)', 'rgb(30,179,253)', 'rgb(232,77,65)', 'rgb(49,203,115)', 'rgb(141,69,170)']`

A list of foreground colors used by the internal provider to render the avatars

### AVATAR_INTERNAL_BACKGROUND

**default**: `'rgb(224,224,224)'`

The background color used by the internal provider

### AVATAR_INTERNAL_PADDING

**default**: `10`

The padding (in percent) used by the internal provider

## Notifications configuration

These settings allow you to customize the notification feature.

### DAYS_AFTER_NOTIFICATION_EXPIRED

**default**: `90`

The delay of days between an handled notification and its deletion.

## Posts configuration

Theses settings allow you to customize the post feature.

### POST_DISCUSSIONS_ENABLED

**default**: `False`

Whether or not discussions should be enabled on posts

### POST_DEFAULT_PAGINATION

**default**: `20`

The default page size for post listing

## Sentry configuration

### SENTRY_DSN

**default**: `None`

The Sentry DSN associated to this udata instance.
If defined, the Sentry support is automatically activated.

`sentry-sdk[flask]` needs to be installed for this to work. This requirement is specified in [`pyproject.toml`](https://github.com/opendatateam/udata/blob/main/pyproject.toml).

### SENTRY_TAGS

**default**: `{}`

A key-value map of extra tags to pass as Sentry context.
See: <https://docs.sentry.io/learn/context/>

### SENTRY_USER_ATTRS

**default**: `['slug', 'email', 'fullname']`

Extra user attributes to add the Sentry context.
See: <https://docs.sentry.io/learn/context/>

### SENTRY_LOGGING

**default**: `'WARNING'`

Minimum log level to be reported to Sentry.

### SENTRY_IGNORE_EXCEPTIONS

**default**: `[]`

A list of extra exceptions to ignore.
udata already ignores Werkzeug `HTTPException` and some internal ones
that don't need to be listed here.

## Read only mode

### READ_ONLY_MODE

**default**: `False`

Enables the app's read only mode.

### METHOD_BLOCKLIST

**default**:
```python
[
    "OrganizationListAPI.post",
    "MembershipRequestAPI.post",
    "MemberAPI.post",
    "ReuseListAPI.post",
    "DatasetListAPI.post",
    "ResourcesAPI.post",
    "UploadNewDatasetResource.post",
    "UploadDatasetResource.post",
    "CommunityResourcesAPI.post",
    "UploadNewCommunityResources.post",
    "ReuploadCommunityResource.post",
    "DiscussionAPI.post",
    "DiscussionsAPI.post",
    "SourcesAPI.post",
    "PreviewSourceConfigAPI.post",
    "FollowAPI.post",
    "ContactPointsListAPI.post",
    "DataservicesAPI.post",
    "TopicsAPI.post",
    "TransferRequestsAPI.post",
]
```

List of API's endpoints to block when `READ_ONLY_MODE` is set to `True`. Endpoints listed here will return a `423` response code to any non-admin request.

## Fixtures

### FIXTURE_DATASET_SLUGS

**default**: `[]`

List of datasets slugs to query to fill the fixture file.

## AI assistant

The chart assistant (`POST /api/1/assistant/chat/`) talks to an OpenAI-compatible provider, such as [Albert](https://albert.sites.beta.gouv.fr/), and reads resource data from [api-tabular](https://github.com/datagouv/api-tabular).

!!! warning
    Each answer is streamed by the API worker that received it, from a background thread. A turn is cut after 120 seconds, but an api-tabular request running at that moment finishes first: each one can take 30 seconds and a tool can chain several, so a worker can be held for about four minutes in the worst case. Before enabling the assistant:

    * size the API workers for the expected concurrent conversations: with the 5 uWSGI processes of the [installation guide](installation.md), five conversations at once leave no worker for the rest of the API;
    * enable threads in uWSGI (`enable-threads = true`);
    * raise the proxy read timeout to about 300 seconds (`uwsgi_read_timeout` or `proxy_read_timeout` with nginx, 60 seconds by default): a turn can stay silent while the model reasons or api-tabular answers, and the timeout message comes at its end.

### AI_BASE_URL

**default**: `None`

Base URL of the OpenAI-compatible provider API (ex: `https://albert.api.etalab.gouv.fr/v1`). The assistant is disabled, and its chat endpoint answers `503`, while it is `None`.

### AI_API_KEY

**default**: `None`

API key sent to the provider. The chat endpoint answers `503` when `AI_BASE_URL` is set without it.

### AI_MODELS

**default**:

```python
[
    {
        "name": "gpt-oss-120b",
        "label": "GPT-OSS-120B",
        "max_output_tokens": 8192,
        "reasoning_effort": None,
    },
    {
        "name": "mistral-medium-3-5",
        "label": "Mistral Medium 3.5",
        "max_output_tokens": 8192,
        "reasoning_effort": None,
    },
]
```

Provider models offered to the user in the assistant, listed by `GET /api/1/assistant/models/` whatever the other settings. The first one is the default model. The chat endpoint answers `503` when the list is empty. Each model is a dict:

* `name` (required): name of the provider model. With Albert, use the `id` of a model listed by `GET /v1/models`, never one of its `aliases`: Albert renames aliases without notice.
* `label`: name displayed to the user. Missing, the `name` is displayed.
* `max_output_tokens`: bound on the tokens of each model response, reasoning included. Missing or `None` keeps the provider default.
* `reasoning_effort`: reasoning effort sent to the provider (`openai_reasoning_effort`). Missing or `None` keeps the provider default; `"none"` disables reasoning on models that would otherwise stream it.

A conversation keeps the model it started with, by its `name`: reordering the list changes the default model of new conversations only. A conversation whose model is renamed or removed can no longer continue: the chat endpoint answers `409` and the user starts a new one.

### AI_MAX_TOKENS_PER_USER_PER_DAY

**default**: `1_000_000`

Tokens, input and output, a user may spend per UTC day over all their conversations. `None` sets no limit. Each conversation stores its tokens, counted after each completed model request: a request cut by a stop or the turn timeout counts nothing, as the provider only sends its usage at the end of the stream. Once the user's tokens of the day reach the limit, the chat endpoint refuses the next message with a `429` and a `Retry-After` until midnight UTC, also given in seconds by the `retry_after` field of its JSON body, before any stream; a turn already running is never cut. Keep it generous, as a guard against abuse rather than a budget: the default is about a hundred ordinary turns.

The provider enforces its own limits too: when Albert answers `429`, the turn ends with an error telling the user when to retry, read from its `Retry-After` or `x-ratelimit-reset-*` headers.

### TABULAR_API_URL

**default**: `None`

Base URL of the api-tabular service (ex: `https://tabular-api.data.gouv.fr`), from which the assistant reads resource profiles and data. Without it, the assistant answers that the tabular service is unavailable.

## Example configuration file

Here a sample configuration file:

```python
DEBUG = True
SEND_MAIL = False

SECRET_KEY = "A unique secret key"
API_TOKEN_SECRET = "A different unique secret key"

SERVER_NAME = "www.data.dev"

DEFAULT_LANGUAGE = "fr"
SITE_ID = "www.data.dev"
SITE_TITLE = "data.dev"

FS_PREFIX = "/s"
FS_ROOT = "/srv/http/www.data.dev/fs"
```

[celery-doc]: http://docs.celeryproject.org/en/latest/userguide/configuration.html
[celery-conf-map]: http://docs.celeryproject.org/en/latest/userguide/configuration.html#conf-old-settings-map
[flask-cache-doc]: https://pythonhosted.org/Flask-Cache/
[flask-mail-doc]: https://flask-mail.readthedocs.io/
[flask-mongoengine-doc]: https://flask-mongoengine.readthedocs.org/
[authlib-doc]: https://docs.authlib.org/en/latest/flask/2/authorization-server.html#server


## Resources modifications publishing

udata may notify external services (ex: [hydra](https://github.com/datagouv/hydra)) about resources modification on the platform.
install, or any other service.


### PUBLISH_ON_RESOURCE_EVENTS

**default**: `False`

Publish resource events to an external service.

### RESOURCES_ANALYSER_URI

**default**: `http://localhost:8000`

URI of the external service receiving the resource events.

### RESOURCES_ANALYSER_API_KEY

**default**: `None`

API key sent in the headers of the endpoint requests as a Bearer token.
