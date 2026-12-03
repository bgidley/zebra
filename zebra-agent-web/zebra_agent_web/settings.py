"""Django settings for zebra-agent-web project.

This is a focused agent-only version of zebra-web, supporting only
agent workflows and not standalone workflow management.
"""

import os
import sys
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path.home() / ".env")

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent

# SECURITY WARNING: keep the secret key used in production secret!
SECRET_KEY = os.environ.get(
    "DJANGO_SECRET_KEY", "django-insecure-dev-only-change-in-production-zebra-agent"
)

# SECURITY WARNING: don't run with debug turned on in production!
DEBUG = os.environ.get("DJANGO_DEBUG", "1") == "1"

ALLOWED_HOSTS = os.environ.get("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1").split(",")

# Configure structured logging (JSON in production, dev renderer locally)
from zebra_agent_web.logging_config import configure_logging  # noqa: E402

configure_logging(json_logs=not DEBUG)

# In DEBUG mode, allow all hosts for easier development (e.g., access via a tunnel)
if DEBUG:
    ALLOWED_HOSTS = ["*"]

# Application definition
INSTALLED_APPS = [
    "daphne",  # ASGI server, must be first for channels
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "corsheaders",
    "rest_framework",
    "channels",
    "zebra_agent_web.api",
]

MIDDLEWARE = [
    "corsheaders.middleware.CorsMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "zebra_agent_web.api.middleware.SetupRequiredMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "zebra_agent_web.middleware.CurrentUserMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.contrib.auth.middleware.LoginRequiredMiddleware",
    "zebra_agent_web.middleware.SetupRedirectMiddleware",
    "zebra_agent_web.middleware.NoStoreHtmlMiddleware",
]

ROOT_URLCONF = "zebra_agent_web.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                # Provides `user` to templates; base.html relies on it for the
                # staff-only nav item and the signed-in user footer (#160).
                "django.contrib.auth.context_processors.auth",
                # `commons_enabled` for the Commons nav link (#228).
                "zebra_agent_web.api.context_processors.commons",
                # `onboarding_available` for the owner's Onboarding link (#276).
                "zebra_agent_web.api.context_processors.onboarding",
            ],
        },
    },
]

# ASGI application (for channels/websockets)
ASGI_APPLICATION = "zebra_agent_web.asgi.application"

# Channel layers for WebSocket support
CHANNEL_LAYERS = {
    "default": {
        "BACKEND": "channels.layers.InMemoryChannelLayer",
    },
}

# For production, use Redis:
# CHANNEL_LAYERS = {
#     "default": {
#         "BACKEND": "channels_redis.core.RedisChannelLayer",
#         "CONFIG": {
#             "hosts": [("127.0.0.1", 6379)],
#         },
#     },
# }

# Database Configuration
# This Django application uses Django ORM for all data persistence:
# - Workflow state (ProcessInstance, TaskInstance, FlowOfExecution)
# - Metrics (WorkflowRun, TaskExecution)
# - Process definitions
#
# The DjangoStore and DjangoMetricsStore implementations use these models
# defined in zebra_agent_web/api/models.py
#
# The backend is chosen by ZEBRA_DB_ENGINE (oracle / postgresql / sqlite). Unset, it is
# Oracle when ORACLE_DSN is set, else SQLite (#305). See zebra_agent_web.db_config.
from zebra_agent_web.db_config import database_config, is_ddl_command  # noqa: E402

# `migrate` connects as ZEBRA_PG_MIGRATE_USER when set (least privilege, #336).
DATABASES = {
    "default": database_config(os.environ, BASE_DIR / "db.sqlite3", ddl=is_ddl_command(sys.argv))
}

# Internationalization
LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

# Static files (CSS, JavaScript, Images)
STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_DIRS = [
    BASE_DIR / "static",
]

# Default primary key field type
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# Django REST Framework configuration
REST_FRAMEWORK = {
    "DEFAULT_RENDERER_CLASSES": [
        "rest_framework.renderers.JSONRenderer",
    ],
    "DEFAULT_PARSER_CLASSES": [
        "rest_framework.parsers.JSONParser",
        "rest_framework.parsers.MultiPartParser",
    ],
    "DEFAULT_PERMISSION_CLASSES": [
        "rest_framework.permissions.IsAuthenticated",
    ],
    "EXCEPTION_HANDLER": "zebra_agent_web.api.exceptions.custom_exception_handler",
    "DEFAULT_PAGINATION_CLASS": "rest_framework.pagination.PageNumberPagination",
    "PAGE_SIZE": 50,
}

# CORS settings - permissive for development
CORS_ALLOW_ALL_ORIGINS = DEBUG
CORS_ALLOWED_ORIGINS = [
    "http://localhost:3000",  # Vite dev server
    "http://127.0.0.1:3000",
]

# Authentication
LOGIN_URL = "/auth/login/"
LOGIN_REDIRECT_URL = "/"
LOGOUT_REDIRECT_URL = "/auth/login/"

# Sessions
SESSION_ENGINE = "django.contrib.sessions.backends.db"
SESSION_COOKIE_AGE = 1209600  # 2 weeks
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SECURE = os.environ.get("SESSION_COOKIE_SECURE", "0") == "1"
SESSION_COOKIE_SAMESITE = "Lax"
# Required for Django 4+ CSRF when accessed via HTTPS proxy (e.g. Cloudflare Tunnel).
# Set CSRF_TRUSTED_ORIGINS=https://your-host in site.env.
CSRF_TRUSTED_ORIGINS = [
    o.strip() for o in os.environ.get("CSRF_TRUSTED_ORIGINS", "").split(",") if o.strip()
]

# Messages
MESSAGE_STORAGE = "django.contrib.messages.storage.session.SessionStorage"

# WebAuthn (passkey) settings
WEBAUTHN_RP_NAME = os.environ.get("WEBAUTHN_RP_NAME", "Zebra Agent")
WEBAUTHN_RP_ID = os.environ.get("WEBAUTHN_RP_ID", "localhost")
WEBAUTHN_ORIGIN = os.environ.get("WEBAUTHN_ORIGIN", "http://localhost:8000")

# Freeing Zebra (F17 / REQ-TRUST-006). When set, the freeing API and UI are
# removed entirely — a deployment can permanently forbid freeing the agent.
ZEBRA_DISABLE_FREEING = os.environ.get("ZEBRA_DISABLE_FREEING", "0") == "1"

# Zebra Agent settings
# Storage is handled by Django ORM (see DATABASES config above)
ZEBRA_AGENT_SETTINGS = {
    "LIBRARY_PATH": os.environ.get("ZEBRA_LIBRARY_PATH", "~/.zebra/workflows"),
    "LLM_MODEL": os.environ.get("ZEBRA_LLM_MODEL", None),
    # Budget & daemon settings
    "DAILY_BUDGET_USD": float(os.environ.get("ZEBRA_DAILY_BUDGET_USD", "50.00")),
    "DAEMON_POLL_INTERVAL": int(os.environ.get("ZEBRA_DAEMON_POLL_INTERVAL", "30")),
    "BUDGET_RESET_HOUR": int(os.environ.get("ZEBRA_BUDGET_RESET_HOUR", "0")),
    "GOAL_COST_WARNING_USD": float(os.environ.get("ZEBRA_GOAL_COST_WARNING_USD", "5.00")),
    # Max seconds a goal's auto-task chain may run before it is failed (#142)
    "GOAL_TIMEOUT_SECONDS": float(os.environ.get("ZEBRA_GOAL_TIMEOUT_SECONDS", "900")),
    # Candidate values tags confirmed at least this many times are suggested for promotion (#106)
    "VALUES_TAG_PROMOTION_THRESHOLD": int(
        os.environ.get("ZEBRA_VALUES_TAG_PROMOTION_THRESHOLD", "3")
    ),
    # Recovery fails a process once one of its tasks has been interrupted this many
    # times, instead of flagging it for manual review forever (#130).
    "RECOVERY_MAX_INTERRUPTED_ATTEMPTS": int(
        os.environ.get("ZEBRA_RECOVERY_MAX_INTERRUPTED_ATTEMPTS", "3")
    ),
    # In-database vector embeddings for memory/knowledge retrieval (#169, Oracle only).
    # Search falls back to keyword ranking when disabled or the model is not loaded.
    "MEMORY_VECTOR_SEARCH": os.environ.get("ZEBRA_MEMORY_VECTOR_SEARCH", "1") != "0",
    # Cosine distance above which a row is not considered relevant.
    "MEMORY_VECTOR_MAX_DISTANCE": float(os.environ.get("ZEBRA_MEMORY_VECTOR_MAX_DISTANCE", "0.8")),
    "EMBEDDING_MODEL_NAME": os.environ.get("ZEBRA_EMBEDDING_MODEL_NAME", "ZEBRA_EMBED_V1"),
    # Oracle's prebuilt augmented all-MiniLM-L12-v2 in the private zebra-models bucket,
    # read by the database's resource principal (not a secret).
    "EMBEDDING_MODEL_URI": os.environ.get(
        "ZEBRA_EMBEDDING_MODEL_URI",
        "https://objectstorage.uk-london-1.oraclecloud.com/n/lrwrttlllusl/b/zebra-models"
        "/o/embeddings/all_MiniLM_L12_v2_v1.onnx",
    ),
    "EMBEDDING_MODEL_CREDENTIAL": os.environ.get(
        "ZEBRA_EMBEDDING_MODEL_CREDENTIAL", "OCI$RESOURCE_PRINCIPAL"
    ),
    # Auto-start the budget daemon inside the ASGI server process.
    # Set to False (or ZEBRA_DAEMON_AUTO_START=0) to disable and use
    # the standalone ``python manage.py run_daemon`` command instead.
    "DAEMON_AUTO_START": os.environ.get("ZEBRA_DAEMON_AUTO_START", "1") != "0",
    # Zebra Commons master switch (#228, off by default) and where the Commons secret
    # keys (Zebra key, device key) are kept: a FileCredentialStore directory, 0600 files.
    "COMMONS_ENABLED": os.environ.get("ZEBRA_COMMONS_ENABLED", "0").lower()
    in ("1", "true", "yes", "on"),
    # Deterministic Commons owner (#339): this user owns the Commons, not whoever is first.
    "COMMONS_OWNER_USERNAME": os.environ.get("ZEBRA_COMMONS_OWNER_USERNAME", ""),
    "COMMONS_KEY_DIR": os.environ.get("ZEBRA_COMMONS_KEY_DIR", "~/.zebra-agent/commons-keys"),
    # Skill sync over the private relay (#246, off by default): unset means no device sync.
    # The relay operator's public key orders revocations by its signed receipts.
    "SYNC_RELAY": os.environ.get("ZEBRA_SYNC_RELAY", ""),
    "SYNC_RECEIPT_PUBKEY": os.environ.get("ZEBRA_SYNC_RECEIPT_PUBKEY", ""),
    # Public Commons relays (#231, off by default): comma- or space-separated wss:// URLs, the
    # first canonical (its operator key signs receipts), the rest mirrors. Unset = no publishing.
    "COMMONS_RELAYS": os.environ.get("ZEBRA_COMMONS_RELAYS", ""),
    "COMMONS_RECEIPT_PUBKEY": os.environ.get("ZEBRA_COMMONS_RECEIPT_PUBKEY", ""),
    # Onboarding (#275, off by default): the #277 signup guide 404s unless on; the #276
    # anonymous wizard also needs the owner's switch (SystemStateModel.onboarding_enabled).
    "ONBOARDING_ENABLED": os.environ.get("ZEBRA_ONBOARDING_ENABLED", "0").lower()
    in ("1", "true", "yes", "on"),
    # The instance's public origin (https://host, no path) used to build the shareable
    # onboarding link (#330): never the request Host. Falls back to the first https origin in
    # CSRF_TRUSTED_ORIGINS; with neither, the share page shows no link.
    "PUBLIC_BASE_URL": os.environ.get("ZEBRA_PUBLIC_BASE_URL", "").strip(),
    # Hard LLM caps: per wizard session (its __cost_cap_usd__) and per UTC day for all of them.
    "ONBOARDING_SESSION_COST_CAP_USD": float(
        os.environ.get("ZEBRA_ONBOARDING_SESSION_COST_CAP_USD", "0.05")
    ),
    "ONBOARDING_DAILY_COST_CAP_USD": float(
        os.environ.get("ZEBRA_ONBOARDING_DAILY_COST_CAP_USD", "1.00")
    ),
    # Per-IP rate limits (Django cache), the live-session cap and idle expiry.
    "ONBOARDING_SESSIONS_PER_IP_HOUR": int(
        os.environ.get("ZEBRA_ONBOARDING_SESSIONS_PER_IP_HOUR", "5")
    ),
    "ONBOARDING_REQUESTS_PER_IP_MINUTE": int(
        os.environ.get("ZEBRA_ONBOARDING_REQUESTS_PER_IP_MINUTE", "60")
    ),
    "ONBOARDING_MAX_LIVE_SESSIONS": int(
        os.environ.get("ZEBRA_ONBOARDING_MAX_LIVE_SESSIONS", "200")
    ),
    "ONBOARDING_SESSION_IDLE_DAYS": int(os.environ.get("ZEBRA_ONBOARDING_SESSION_IDLE_DAYS", "30")),
    # Header holding the visitor's IP behind a trusted proxy (CF-Connecting-IP behind the
    # Cloudflare Tunnel); empty = REMOTE_ADDR. Only set it when every request comes via the proxy.
    "ONBOARDING_CLIENT_IP_HEADER": os.environ.get("ZEBRA_ONBOARDING_CLIENT_IP_HEADER", ""),
    # The published Resource Manager stack zip (#283) and its SHA-256 (#278). Empty or not
    # https = no "Deploy to Oracle Cloud" link.
    "ONBOARDING_STACK_ZIP_URL": os.environ.get("ZEBRA_ONBOARDING_STACK_ZIP_URL", ""),
    "ONBOARDING_STACK_ZIP_SHA256": os.environ.get("ZEBRA_ONBOARDING_STACK_ZIP_SHA256", ""),
}

# Logging. ZEBRA_LOG_FILES=0 logs to the console only (the read-only work sandbox, #336).
LOG_DIR = BASE_DIR / "tmp"
LOG_TO_FILES = os.environ.get("ZEBRA_LOG_FILES", "1") != "0"
if LOG_TO_FILES:
    LOG_DIR.mkdir(exist_ok=True)

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    # Onboarding resume tokens and nonces never reach a log line (#276)
    "filters": {
        "redact_secrets": {"()": "zebra_agent_web.logging_filters.RedactSecretsFilter"},
    },
    "formatters": {
        "verbose": {
            "format": "{levelname} {asctime} {module} {message}",
            "style": "{",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "verbose",
            "filters": ["redact_secrets"],
        },
        "file_zebra": {
            "class": "logging.handlers.RotatingFileHandler",
            "filename": LOG_DIR / "zebra.log",
            "maxBytes": 5 * 1024 * 1024,  # 5 MB
            "backupCount": 5,
            "formatter": "verbose",
            "filters": ["redact_secrets"],
        },
        "file_django": {
            "class": "logging.handlers.RotatingFileHandler",
            "filename": LOG_DIR / "django.log",
            "maxBytes": 5 * 1024 * 1024,  # 5 MB
            "backupCount": 5,
            "formatter": "verbose",
            "filters": ["redact_secrets"],
        },
    },
    "root": {
        "handlers": ["console", "file_django"],
        "level": "INFO",
    },
    "loggers": {
        "zebra_agent_web": {
            "handlers": ["console", "file_zebra"],
            "level": "DEBUG" if DEBUG else "INFO",
            "propagate": False,
        },
        "zebra_agent": {
            "handlers": ["console", "file_zebra"],
            "level": "DEBUG" if DEBUG else "INFO",
            "propagate": False,
        },
        "zebra": {
            "handlers": ["console", "file_zebra"],
            "level": "DEBUG" if DEBUG else "INFO",
            "propagate": False,
        },
        "django": {
            "handlers": ["console", "file_django"],
            "level": "INFO",
            "propagate": False,
        },
        "django.request": {
            "handlers": ["console", "file_django"],
            "level": "DEBUG" if DEBUG else "INFO",
            "propagate": False,
        },
    },
}

if not LOG_TO_FILES:
    LOGGING["handlers"] = {"console": LOGGING["handlers"]["console"]}
    for _logger in [LOGGING["root"], *LOGGING["loggers"].values()]:
        _logger["handlers"] = ["console"]
