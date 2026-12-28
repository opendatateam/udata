from datetime import timedelta

from kombu import Exchange, Queue
from tlds import tld_set

from udata.i18n import lazy_gettext as _

HOUR = 60 * 60


class Defaults:
    DEBUG = False
    TESTING = False
    SEND_MAIL = True
    LANGUAGES = {
        "en": "English",
        "fr": "Français",
        "es": "Español",
        "pt": "Português",
        "sr": "Српски",
        "de": "Deutsch",
    }
    DEFAULT_LANGUAGE = "en"
    DEFAULT_COUNTRY_CODE = "fr"
    SECRET_KEY = "Default uData secret key"
    CONTACT_EMAIL = "contact@example.org"

    CDATA_BASE_URL = None

    MONGODB_HOST = "mongodb://localhost:27017/udata"
    MONGODB_CONNECT = False  # Lazy connexion for Fork-safe usage

    # Search configuration
    ELASTICSEARCH_URL = None
    ELASTICSEARCH_INDEX_BASENAME = None

    # BROKER_TRANSPORT = 'redis'
    CELERY_BROKER_URL = "redis://localhost:6379"
    CELERY_BROKER_TRANSPORT_OPTIONS = {
        "fanout_prefix": True,
        "fanout_patterns": True,
    }
    CELERY_RESULT_BACKEND = "redis://localhost:6379"
    CELERY_RESULT_EXPIRES = 6 * HOUR  # Results are kept 6 hours
    CELERY_TASK_IGNORE_RESULT = True
    CELERY_TASK_SERIALIZER = "pickle"
    CELERY_RESULT_SERIALIZER = "pickle"
    CELERY_ACCEPT_CONTENT = ["pickle", "json"]
    CELERY_WORKER_HIJACK_ROOT_LOGGER = False
    CELERY_BEAT_SCHEDULER = "udata.core.jobs.scheduler.Scheduler"

    # Default celery routing
    CELERY_TASK_DEFAULT_QUEUE = "default"
    CELERY_TASK_QUEUES = (
        # Default queue (on default exchange)
        Queue("default", routing_key="task.#"),
        # High priority for urgent tasks
        Queue("high", Exchange("high", type="topic"), routing_key="high.#"),
        # Low priority for slow tasks
        Queue("low", Exchange("low", type="topic"), routing_key="low.#"),
    )
    CELERY_TASK_DEFAULT_EXCHANGE = "default"
    CELERY_TASK_DEFAULT_EXCHANGE_TYPE = "topic"
    CELERY_TASK_DEFAULT_ROUTING_KEY = "task.default"
    CELERY_TASK_ROUTES = "udata.tasks.router"

    CACHE_KEY_PREFIX = "udata-cache"
    CACHE_TYPE = "flask_caching.backends.RedisCache"

    # Flask mail settings

    MAIL_DEFAULT_SENDER = "webmaster@udata"
    MAIL_LOGO_URL = "https://www.data.gouv.fr/nuxt_images/udata_mails_external_logo.png"

    # Flask security settings

    SESSION_COOKIE_SECURE = True
    # 'Lax' prevents the session cookie from being sent on cross-site subrequests
    # (the CSRF/CORS exfiltration vector), while still flowing on same-site
    # requests from the front-end (cdata shares udata's registrable domain) and
    # on top-level navigations. Can be tightened to 'Strict' or, if the front-end
    # lives on a different registrable domain, set to 'None' (requires Secure).
    # See https://flask.palletsprojects.com/en/2.3.x/security/#security-cookie
    SESSION_COOKIE_SAMESITE = "Lax"

    # Origins allowed to make *credentialed* cross-origin requests to the API.
    # Other origins still get anonymous (`Access-Control-Allow-Origin: *`) access.
    # The `CDATA_BASE_URL` origin is always allowed (see `udata.cors`).
    CORS_ALLOWED_ORIGINS = []
    SECURITY_USE_REGISTER_V2 = True

    # Flask-Security-Too settings

    SECURITY_TRACKABLE = True
    SECURITY_REGISTERABLE = True
    SECURITY_CONFIRMABLE = True
    SECURITY_RECOVERABLE = True
    SECURITY_CHANGEABLE = True

    # Flask-Security lowered its default to 2 days in 5.9.0
    SECURITY_CONFIRM_EMAIL_WITHIN = timedelta(days=5)

    SECURITY_PASSWORD_HASH = "bcrypt"
    SECURITY_PASSWORD_NORMALIZE_FORM = "NFKD"
    SECURITY_PASSWORD_LENGTH_MIN = 8
    SECURITY_PASSWORD_REQUIREMENTS_LOWERCASE = True
    SECURITY_PASSWORD_REQUIREMENTS_DIGITS = True
    SECURITY_PASSWORD_REQUIREMENTS_UPPERCASE = True
    SECURITY_PASSWORD_REQUIREMENTS_SYMBOLS = False

    SECURITY_LOGIN_URL = "/login/"
    SECURITY_LOGOUT_URL = "/logout/"
    SECURITY_REGISTER_URL = "/register/"
    SECURITY_CONFIRM_URL = "/confirm/"
    SECURITY_CHANGE_URL = "/change/"
    SECURITY_RESET_URL = "/reset/"
    SECURITY_CHANGE_EMAIL_URL = "/change-email"
    SECURITY_GET_CSRF = "/get-csrf"

    # See https://flask-security.readthedocs.io/en/stable/configuration.html#SECURITY_REDIRECT_BEHAVIOR
    # We do not define all the URLs requested in the documentation because most of the time we do JSON requests in cdata
    # and catch errors instead of followings the redirects.
    # The only place where we don't have control over the redirect is when the user is clicking a link directly to udata
    # (instead of a link to `cdata`) as in /confirm. When the user is clicking on the confirmation link, he's redirected
    # to `confirm_change_email` endpoint, and then udata redirect him to the homepage of `cdata` with a custom flash message.
    SECURITY_REDIRECT_BEHAVIOR = "spa"
    # SECURITY_POST_OAUTH_LOGIN_VIEW = ""    # SECURITY_OAUTH_ENABLE is disabled
    # SECURITY_LOGIN_ERROR_VIEW = ""         # We don't follow the redirects since we do JSON POST requests during login
    # SECURITY_CONFIRM_ERROR_VIEW = ""       # Manually changed in `confirm_change_email` and set at runtime. See :SecurityPostConfirmViewAtRuntime
    # SECURITY_POST_CHANGE_EMAIL_VIEW = ""   # We don't follow the redirects since we do JSON POST requests during change email
    # SECURITY_CHANGE_EMAIL_ERROR_VIEW = ""  # We don't follow the redirects since we do JSON POST requests during change email
    # SECURITY_POST_CONFIRM_VIEW = ""        # Set at runtime. See :SecurityPostConfirmViewAtRuntime
    # SECURITY_RESET_ERROR_VIEW = ""         # We don't follow the redirects since we do JSON POST requests during request reset
    # SECURITY_RESET_VIEW = ""               # We don't follow the redirects since we do JSON POST requests during request reset

    SECURITY_SPA_ON_SAME_DOMAIN = False

    SECURITY_PASSWORD_SALT = "Default uData secret password salt"
    SECURITY_CONFIRM_SALT = "Default uData secret confirm salt"
    SECURITY_RESET_SALT = "Default uData secret reset salt"
    SECURITY_REMEMBER_SALT = "Default uData remember salt"

    SECURITY_EMAIL_SENDER = MAIL_DEFAULT_SENDER

    SECURITY_EMAIL_SUBJECT_REGISTER = _("Welcome")
    SECURITY_EMAIL_SUBJECT_CONFIRM = _("Please confirm your email")
    SECURITY_EMAIL_SUBJECT_PASSWORDLESS = _("Login instructions")
    SECURITY_EMAIL_SUBJECT_PASSWORD_NOTICE = _("Your password has been reset")
    SECURITY_EMAIL_SUBJECT_PASSWORD_CHANGE_NOTICE = _("Your password has been changed")
    SECURITY_EMAIL_SUBJECT_PASSWORD_RESET = _("Password reset instructions")

    SECURITY_RETURN_GENERIC_RESPONSES = False

    # Two-Factor Authentication settings
    SECURITY_TWO_FACTOR = False
    SECURITY_TWO_FACTOR_REQUIRED = False  # Not required by default
    SECURITY_TWO_FACTOR_REQUIRED_FOR_ADMIN = False
    SECURITY_TWO_FACTOR_REQUIRED_FOR_CERTIFIED_ORGS = False
    SECURITY_TWO_FACTOR_ENABLED_METHODS = ["authenticator"]
    SECURITY_TOTP_SECRETS = {"1": "the udata totp secret"}
    SECURITY_TOTP_ISSUER = "udata"
    SECURITY_TWO_FACTOR_AUTHENTICATOR_VALIDITY = 30
    SECURITY_TWO_FACTOR_ALWAYS_VALIDATE = True
    SECURITY_TWO_FACTOR_RESCUE_EMAIL = False  # We won't send a rescue code by mail
    SECURITY_TWO_FACTOR_RESCUE_MAIL = (
        "no-reply@data.gouv.fr"  # Should be a contact email for account rescue
    )
    # Make ProConnect ask the agent for a second factor. Agents whose identity provider
    # offers none are then denied access at ProConnect, without coming back.
    PROCONNECT_REQUIRE_SECOND_FACTOR = False

    # Inactive users settings
    YEARS_OF_INACTIVITY_BEFORE_DELETION = None
    DAYS_BEFORE_ACCOUNT_INACTIVITY_NOTIFY_DELAY = 30
    MAX_NUMBER_OF_USER_INACTIVITY_NOTIFICATIONS = 200

    # You can activate CaptchEtat, a captcha.com integration by providing
    # CAPTCHETAT_BASE_URL, CAPTCHETAT_OAUTH_BASE_URL, CAPTCHETAT_CLIENT_ID and CAPTCHETAT_CLIENT_SECRET
    CAPTCHETAT_BASE_URL = None
    CAPTCHETAT_OAUTH_BASE_URL = None
    CAPTCHETAT_CLIENT_ID = None
    CAPTCHETAT_CLIENT_SECRET = None
    CAPTCHETAT_TOKEN_CACHE_KEY = "captchetat-bearer-token"
    CAPTCHETAT_STYLE_NAME = "captchaFR"

    # Sentry configuration
    SENTRY_DSN = None
    SENTRY_TAGS = {}
    SENTRY_USER_ATTRS = ["slug", "email", "fullname"]
    SENTRY_LOGGING = "WARNING"
    SENTRY_IGNORE_EXCEPTIONS = []
    SENTRY_SAMPLE_RATE: float = 1.0

    # Flask WTF settings
    CSRF_SESSION_KEY = "Default uData csrf key"

    # Sitemap settings
    SITEMAP_S3_BUCKET: str | None = None
    SITEMAP_S3_FILENAME_PREFIX: str = "sitemaps"
    SITEMAP_URLS_PER_FILE: int = 50000
    SITEMAP_BASE_URL: str | None = None

    AUTO_INDEX = True

    SITE_ID = "default"
    SITE_TITLE = "uData"
    SITE_KEYWORDS = ["opendata", "udata"]
    SITE_AUTHOR_URL = None
    SITE_AUTHOR = "Udata"

    TERMS_OF_USE_URL = None
    TERMS_OF_USE_DELETION_ARTICLE = None
    TELERECOURS_URL = None

    DATASET_HIDDEN_BADGES = []

    HARVESTER_BACKENDS = []

    STATIC_DIRS = []

    # API Token settings
    API_TOKEN_PREFIX = "udata_"
    API_TOKEN_SECRET = ""

    # OAuth 2 settings
    OAUTH2_REFRESH_TOKEN_GENERATOR = True
    OAUTH2_TOKEN_EXPIRES_IN = {
        "authorization_code": 30 * 24 * HOUR,
        "refresh_token": 30 * 24 * HOUR,
        "client_credentials": 30 * 24 * HOUR,
    }
    # Counted from the expiration of the access token the refresh token came with.
    OAUTH2_REFRESH_TOKEN_EXPIRES_IN = 30 * 24 * HOUR
    OAUTH2_ALLOW_WILDCARD_IN_REDIRECT_URI = False

    MD_ALLOWED_TAGS = [
        "a",
        "abbr",
        "acronym",
        "b",
        "br",
        "blockquote",
        "code",
        "dd",
        "del",
        "div",
        "dl",
        "dt",
        "em",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "hr",
        "i",
        "img",
        "li",
        "ol",
        "p",
        "pre",
        "small",
        "span",
        "strong",
        "ul",
        "sup",
        "sub",
        "table",
        "td",
        "th",
        "tr",
        "tbody",
        "thead",
        "tfooter",
        "details",
        "summary",
        # 'title',
    ]

    MD_ALLOWED_ATTRIBUTES = {
        "a": ["href", "title", "rel", "data-tooltip"],
        "abbr": ["title"],
        "acronym": ["title"],
        "div": ["class"],
        "img": ["alt", "src", "title"],
    }

    MD_ALLOWED_STYLES = []

    # Extracted from https://github.github.com/gfm/#disallowed-raw-html-extension-
    MD_FILTERED_TAGS = [
        "title",
        "textarea",
        "style",
        "xmp",
        "iframe",
        "noembed",
        "noframes",
        "script",
        "plaintext",
    ]

    MD_ALLOWED_PROTOCOLS = ["http", "https", "ftp", "ftps", "mailto"]

    # Tags constraints
    TAG_MIN_LENGTH = 3
    TAG_MAX_LENGTH = 96

    # Optionnal license groups used for a select input group widget
    # in admin dataset edit view.
    # A list of tuples, each tuple describing a group with its title and
    # a list of licenses associated. Translations are not supported.
    # Example:
    # LICENSE_GROUPS = [
    #     ("Autorités administratives", [
    #         {"value": "lov2", "recommended": True, "description": "Recommandée", "code": "etalab-2.0"},
    #         {"value": "notspecified", "description": "Le Code des relations entre le public et l’administration ne s’applique pas"}]),
    #     ("Tous producteurs", [
    #         {"value": "lov2", "recommended": True, "description": "Recommandée"},
    #         {"value": "cc-by", "code": "CC-BY"},
    #         {"value": "notspecified"}])
    # ]
    LICENSE_GROUPS = None

    DELAY_BEFORE_REMINDER_NOTIFICATION = 30  # Days

    DELAY_BEFORE_APPEARING_IN_RSS_FEED = 10  # Hours

    # Harvest settings
    ###########################################################################
    HARVEST_ENABLE_MANUAL_RUN = False

    HARVEST_PREVIEW_MAX_ITEMS = 20

    # Development setting to allow minimizing the number of harvested items
    HARVEST_MAX_ITEMS = None

    # Harvesters are scheduled at midnight by default
    HARVEST_DEFAULT_SCHEDULE = "0 0 * * *"

    # The number of days of harvest jobs to keep (ie. number of days of history kept)
    HARVEST_JOBS_RETENTION_DAYS = 365

    # The number of days since last harvesting date when a missing dataset is archived
    HARVEST_AUTOARCHIVE_GRACE_DAYS = 7

    HARVEST_VALIDATION_CONTACT_FORM = None

    HARVEST_MAX_CATALOG_SIZE_IN_MONGO = None  # Defaults to the size of a MongoDB document
    HARVEST_GRAPHS_S3_BUCKET = None  # If the catalog is bigger than `HARVEST_MAX_CATALOG_SIZE_IN_MONGO` store the graph inside S3 instead of MongoDB
    HARVEST_GRAPHS_S3_FILENAME_PREFIX = ""  # Useful to store the graphs inside a subfolder of the bucket. For example by setting `HARVEST_GRAPHS_S3_FILENAME_PREFIX = 'graphs/'`

    HARVEST_ISO19139_XSLT_URL = "https://raw.githubusercontent.com/datagouv/iso-19139-to-dcat-ap/refs/heads/3.x-datagouv/iso-19139-to-dcat-ap.xsl"

    # S3 connection details
    ###########################################################################
    S3_URL = None
    S3_ACCESS_KEY_ID = None
    S3_SECRET_ACCESS_KEY = None

    # Specific support for hvd:
    # - map HVD categories URIs to keywords
    HVD_SUPPORT = True

    # Specific support for inspire:
    # - add inspire keyword during harvest if GEMETE INSPIRE thesaurus is used in DCAT.theme
    INSPIRE_SUPPORT = True

    DELETE_ME = True

    # Optimize uploaded images
    FS_IMAGES_OPTIMIZE = True

    # Default resources extensions whitelist

    ALLOWED_ARCHIVE_EXTENSIONS = [
        # Archives
        "tar",
        "gz",
        "tgz",
        "rar",
        "zip",
        "7z",
        "xz",
        "bz2",
    ]

    ALLOWED_RESOURCES_EXTENSIONS = ALLOWED_ARCHIVE_EXTENSIONS + [
        # Base
        "csv",
        "txt",
        "md",
        "json",
        "pdf",
        "xml",
        "rtf",
        "xsd",
        # OpenOffice
        "ods",
        "odt",
        "odp",
        "odg",
        # Microsoft Office
        "xls",
        "xlsx",
        "doc",
        "docx",
        "pps",
        "ppt",
        # Images
        "jpeg",
        "jpg",
        "jpe",
        "gif",
        "png",
        "dwg",
        "svg",
        "tiff",
        "ecw",
        "svgz",
        "jp2",
        "webp",
        # Geo
        "shp",
        "kml",
        "kmz",
        "gpx",
        "shx",
        "ovr",
        "geojson",
        "gpkg",
        # Meteorology
        "grib2",
        # RDF
        "rdf",
        "ttl",
        "n3",
        # Misc
        "dbf",
        "prj",
        "sql",
        "sqlite",
        "db",
        "epub",
        "sbn",
        "sbx",
        "cpg",
        "lyr",
        "owl",
        "dxf",
        "ics",
        "ssim",
        "other",
    ]

    ALLOWED_RESOURCES_MIMES = [
        "text/csv",
        "application/json",
        "application/pdf",
        "application/msword",
        "application/vnd",
        "application/vnd.geo+json",
        "application/zip",
        "application/x-tar",
        "application/x-bzip",
        "application/x-bzip2",
        "application/x-7z-compressed",
        "application/x-rar-compressed",
        "application/epub+zip",
        "application/rtf",
        "application/rdf+xml",
        "application/xml",
        "application/xhtml+xml",
        "image/bmp",
        "image/jpeg",
        "image/png",
        "image/svg+xml",
        "image/webp",
        "text/html",
        "text/calendar",
        "text/markdown",
        "text/plain",
        "text/xml",
        "text/turtle",
    ]

    # How much time upload chunks, and content images nothing shows, are kept before cleanup
    UPLOAD_MAX_RETENTION = 24 * HOUR

    # Avatar providers parameters
    # Overrides themes and default parameters
    # if set to anything else than `None`
    ###########################################################################
    # avatar provider used to render user avatars
    # Number of blocks used by the internal provider
    AVATAR_INTERNAL_SIZE = 7
    # List of foreground colors used by the internal provider
    AVATAR_INTERNAL_FOREGROUND = [
        "rgb(45,79,255)",
        "rgb(254,180,44)",
        "rgb(226,121,234)",
        "rgb(30,179,253)",
        "rgb(232,77,65)",
        "rgb(49,203,115)",
        "rgb(141,69,170)",
    ]
    # Background color used by the internal provider
    AVATAR_INTERNAL_BACKGROUND = "rgb(224,224,224)"
    # Padding (in percent) used by the internal provider
    AVATAR_INTERNAL_PADDING = 10

    # Notification settings
    ###########################################################################
    # Notifications are deleted after being handled for 90 days
    DAYS_AFTER_NOTIFICATION_EXPIRED = 90

    # Discussion settings
    ###########################################################################
    # Allow-list of domains accepted as `extras.notification.external_url`
    # on a discussion. Supports fnmatch wildcards (e.g. `*.data.gouv.fr`).
    # The accept-list prevents arbitrary external links from being injected
    # in notification emails.
    DISCUSSION_ALLOWED_EXTERNAL_DOMAINS = []

    # Post settings
    ###########################################################################
    # Discussions on posts are disabled by default
    POST_DISCUSSIONS_ENABLED = False
    # Default pagination size on listing
    POST_DEFAULT_PAGINATION = 20

    # Organization settings
    ###########################################################################
    # The business identification format to use for validation
    ORG_BID_FORMAT = "siret"

    # Preview settings
    ###########################################################################
    # Preview mode can be either `iframe` or `page` or `None`
    PREVIEW_MODE = "iframe"

    # URLs validation settings
    ###########################################################################
    # Whether or not to allow private URLs (private IPs...) submission
    URLS_ALLOW_PRIVATE = False
    # Whether or not to allow local URLs (localhost...) submission.
    URLS_ALLOW_LOCAL = False
    # Wheter or not to resolve hostname to verify for private or local IP.
    URLS_RESOLVE_HOSTNAME = True
    # Whether or not to allow credentials in URLs submission.
    URLS_ALLOW_CREDENTIALS = True
    # List of allowed URL schemes.
    URLS_ALLOWED_SCHEMES = ("http", "https", "ftp", "ftps")
    # List of allowed TLDs.
    URLS_ALLOWED_TLDS = tld_set

    # Export CSVs of model objects as resources of a dataset
    ########################################################
    EXPORT_CSV_MODELS = (
        "dataset",
        "resource",
        "discussion",
        "organization",
        "reuse",
        "dataservice",
        "tag",
        "harvest",
    )
    EXPORT_CSV_DATASET_ID = None
    EXPORT_CSV_ARCHIVE_S3_BUCKET = None  # If this setting is set, an archive is uploaded to the corresponding S3 bucket every first day of the month (if export-csv is scheduled to run daily)
    EXPORT_CSV_ARCHIVE_S3_FILENAME_PREFIX = ""  # Useful to store the csv archives inside a subfolder of the bucket, ie setting 'csv-catalog-archives/'`

    # Autocomplete parameters
    #########################
    SEARCH_AUTOCOMPLETE_ENABLED = True
    SEARCH_AUTOCOMPLETE_DEBOUNCE = 200  # in ms

    # Archive parameters
    ####################
    ARCHIVE_COMMENT_USER_ID = None
    ARCHIVE_COMMENT_TITLE = _("This dataset has been archived")

    # Transport extras
    ##################
    TRANSPORT_DATASETS_URL = None

    # Ecologie extras
    #################
    # Datasets in this topic get the ecologie:universe extra
    ECOLOGIE_TOPIC_ID = None

    # Schemas parameters
    ####################
    SCHEMA_CATALOG_URL = None

    API_DOC_EXTERNAL_LINK = (
        "https://guides.data.gouv.fr/publier-des-donnees/guide-data.gouv.fr/api/reference"
    )

    # Dataset recommendations
    #########################
    RECOMMENDATIONS_SOURCES = {}

    # Read Only Mode
    ####################
    # This mode can be used to mitigate a spam attack for example.
    # It disables the methods listed in the following block list.
    READ_ONLY_MODE = False
    METHOD_BLOCKLIST = [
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

    # New admin URL
    ####################
    # This setting will add a banner on the old udata admin with a link to a new admin
    NEW_ADMIN_URL = None

    FIXTURE_DATASET_SLUGS = []
    PUBLISH_ON_RESOURCE_EVENTS = False
    RESOURCES_ANALYSER_URI = "http://localhost:8000"
    RESOURCES_ANALYSER_API_KEY = None

    # Datasets quality settings
    ###########################################################################
    QUALITY_DESCRIPTION_LENGTH = 100

    # Spam settings
    ###########################################################################
    SPAM_WORDS = []
    SPAM_ALLOWED_LANGS = []
    SPAM_MINIMUM_STRING_LENGTH_FOR_LANG_CHECK = 30

    # Notification settings
    ###########################################################################
    TCHAP_HOMESERVER = None
    TCHAP_ROOM_ID = None
    TCHAP_BOT_TOKEN = None

    # DOI (DataCite) settings
    ###########################################################################
    DOI_PREFIX = None
    DOI_REPO_USER = None
    DOI_REPO_PASSWORD = None
    DOI_PLATFORM_URI = None

    # Tabular API Dataservice ID
    ###########################################################################
    TABULAR_API_DATASERVICE_ID = None

    TABULAR_EXPLORE_URL = None
    TABULAR_ALLOW_REMOTE = True
    # api-tabular, read by the AI assistant for resource profiles and data.
    TABULAR_API_URL = None

    # AI assistant settings (see docs/adapting-settings.md)
    ###########################################################################
    # The assistant is disabled while AI_BASE_URL is None.
    AI_BASE_URL = None
    AI_API_KEY = None
    # The first one is the default model, the others are offered to the user. `name`: the `id` of
    # a model listed by `GET /v1/models`, never one of its `aliases`. `label`: the name displayed.
    AI_MODELS = [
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
    # Tokens a user may spend per UTC day, over all their conversations; None for no limit.
    AI_MAX_TOKENS_PER_USER_PER_DAY = 1_000_000
    # Langfuse tracing of the assistant: on only when all three are set (assistant.observability).
    LANGFUSE_PUBLIC_KEY = None
    LANGFUSE_SECRET_KEY = None
    LANGFUSE_BASE_URL = None
    # The Langfuse environment of the traces (lowercase letters, digits, `-` and `_`).
    LANGFUSE_ENVIRONMENT = None
    # An evaluation instance: turns are traced with their content unless a consent says
    # otherwise, those tagged `eval` always, and a caller's `traceparent` may parent them.
    # Off, a turn keeps only its metadata without a consent to more.
    AI_TRACE_EVAL = False

    # JSON-LD settings
    ###########################################################################
    MAX_RESOURCES_IN_JSON_LD = 20

    # Metrics settings
    ###########################################################################
    METRICS_API = None

    # Géoplateforme (geopf) integration
    ###########################################################################
    GEOPF_API_BASE = "https://data.geopf.fr/api"
    # Base URL of the cartes.gouv.fr dashboard, used to build fiche URLs.
    GEOPF_DASHBOARD_BASE = "https://cartes.gouv.fr"
    # Resource formats eligible for push. Only gpkg is actually processed today
    # (see udata/geopf/srs.py), so adding a format here without SRS-detection
    # support for it would just fail at upload time.
    GEOPF_PUSHABLE_FORMATS = frozenset({"gpkg"})
    # Maximum size (bytes) of a resource file materialized to disk for a push,
    # whether downloaded from a remote URL or copied from local storage.
    GEOPF_MAX_FILE_SIZE = 1_000_000_000  # 1 GB
    # Per-request timeout (seconds) for calls to the geopf API.
    GEOPF_REQUEST_TIMEOUT = 120
    # Max duration (seconds) of an upload-checks or processing poll loop.
    GEOPF_POLL_TIMEOUT = 1800
    # OAuth2/OIDC client registration against geopf's Keycloak (sso.geopf.fr, realm geoplateforme).
    GEOPF_OAUTH_CLIENT_ID = None
    GEOPF_OAUTH_CLIENT_SECRET = None
    GEOPF_OAUTH_OPENID_CONF_URL = (
        "https://sso.geopf.fr/realms/geoplateforme/.well-known/openid-configuration"
    )
    GEOPF_OAUTH_SCOPE = "openid"
    # Fernet key used to encrypt GeopfToken.access_token/refresh_token at rest.
    GEOPF_TOKEN_ENCRYPTION_KEY = None

    # Format families for search filtering
    ###########################################################################
    TABULAR_FORMATS = frozenset({"csv", "parquet", "xls", "xlsx", "ods", "tsv", "csv.gz"})
    MACHINE_READABLE_FORMATS = frozenset({"json", "xml", "rdf", "sql", "jsonl", "ndjson"})
    GEOGRAPHICAL_FORMATS = frozenset(
        {
            "shp",
            "kml",
            "kmz",
            "gpx",
            "shx",
            "ovr",
            "geojson",
            "gpkg",
            "pmtiles",
            "mbtiles",
            "wms",
            "wfs",
            "ogc:wms",
            "ogc:wfs",
        }
    )
    DOCUMENTS_FORMATS = frozenset({"pdf", "doc", "docx", "md", "txt", "html", "htm", "rtf", "odt"})


class Testing:
    """Sane values for testing. Should be applied as override"""

    TESTING = True
    # related to https://github.com/noirbizarre/flask-restplus/commit/93e412789f1ef8d1d2eab837f15535cf79bd144d#diff-68876137696247abc8c123622c73a11f
    # this keeps our legacy tests from failing, we should probably fix the tests instead someday
    PROPAGATE_EXCEPTIONS = False
    SEND_MAIL = False
    WTF_CSRF_ENABLED = False
    AUTO_INDEX = False
    CELERY_TASK_ALWAYS_EAGER = True
    CELERY_TASK_EAGER_PROPAGATES = True
    TEST_WITH_PLUGINS = False
    HARVESTER_BACKENDS = ["factory"]
    CACHE_TYPE = "flask_caching.backends.NullCache"
    CACHE_NO_NULL_WARNING = True
    DEBUG_TOOLBAR = False
    SERVER_NAME = "local.test"
    DEFAULT_LANGUAGE = "fr"
    LOGGER_HANDLER_POLICY = "never"
    CELERYD_HIJACK_ROOT_LOGGER = False
    URLS_ALLOW_LOCAL = True  # Test server URL is local.test
    URLS_RESOLVE_HOSTNAME = False
    URLS_ALLOWED_TLDS = tld_set | {"test"}
    URLS_ALLOW_PRIVATE = False
    FS_IMAGES_OPTIMIZE = True
    SECURITY_EMAIL_VALIDATOR_ARGS = {
        "check_deliverability": False
    }  # Disables deliverability for email domain name
    SECURITY_TWO_FACTOR = True  # should be set before security init_app for views to be loaded
    PUBLISH_ON_RESOURCE_EVENTS = False
    CDATA_BASE_URL = None
    SCHEMA_CATALOG_URL = None
    API_TOKEN_SECRET = "test-secret"
    SPAM_WORDS = []
    SPAM_ALLOWED_LANGS = []
    DATASET_HIDDEN_BADGES = []
    ELASTICSEARCH_URL = None
    ELASTICSEARCH_INDEX_BASENAME = "udata-test"
    AI_BASE_URL = None
    AI_API_KEY = None
    TABULAR_API_URL = None
    # Never trace tests to the Langfuse of a local udata.cfg.
    LANGFUSE_PUBLIC_KEY = None
    LANGFUSE_SECRET_KEY = None
    LANGFUSE_BASE_URL = None
    LANGFUSE_ENVIRONMENT = None
    AI_TRACE_EVAL = False


class Debug(Defaults):
    DEBUG = True
    SEND_MAIL = False
    DEBUG_TB_INTERCEPT_REDIRECTS = False
    DEBUG_TB_PANELS = (
        "flask_debugtoolbar.panels.versions.VersionDebugPanel",
        "flask_debugtoolbar.panels.timer.TimerDebugPanel",
        "flask_debugtoolbar.panels.headers.HeaderDebugPanel",
        "flask_debugtoolbar.panels.request_vars.RequestVarsDebugPanel",
        "flask_debugtoolbar.panels.config_vars.ConfigVarsDebugPanel",
        "flask_debugtoolbar.panels.template.TemplateDebugPanel",
        "flask_debugtoolbar.panels.logger.LoggingPanel",
        "flask_debugtoolbar.panels.profiler.ProfilerDebugPanel",
    )
    CACHE_TYPE = "flask_caching.backends.NullCache"
    CACHE_NO_NULL_WARNING = True
