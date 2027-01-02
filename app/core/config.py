import logging
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import certifi
from pydantic import ValidationInfo, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger("crm.config")

_TRUE_VALUES = {"true", "1", "yes"}
_FALSE_VALUES = {"false", "0", "no"}

_BOOLEAN_DEFAULTS = {
    "convert_inline_uploads_on_startup": False,
    "enable_docs": False,
    "expose_reset_token": False,
    "smtp_use_tls": True,
    "seed_on_startup": False,
}


def parse_bool_env(val: object, field_name: str, default: bool) -> bool:
    """Parse boolean environment variables case-insensitively with surrounding
    whitespace ignored. Returns `default` and logs a concise one-line error on invalid values."""
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        if val == 1:
            return True
        if val == 0:
            return False
        env_var = field_name.upper()
        logger.error("Invalid boolean value for environment variable %s; falling back to %s", env_var, default)
        return default
    if isinstance(val, str):
        cleaned = val.strip().lower()
        if cleaned in _TRUE_VALUES:
            return True
        if cleaned in _FALSE_VALUES:
            return False
        env_var = field_name.upper()
        logger.error("Invalid boolean value for environment variable %s; falling back to %s", env_var, default)
        return default

    env_var = field_name.upper()
    logger.error("Invalid boolean value for environment variable %s; falling back to %s", env_var, default)
    return default


class Settings(BaseSettings):
    """Application settings loaded from environment / .env file."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    @model_validator(mode="before")
    @classmethod
    def _strip_whitespace(cls, data: object) -> object:
        """Trim leading / trailing spaces, tabs, \r and \n from every value read from the
        environment or .env, BEFORE type parsing (a secret saved as "true\n" crashed
        production: bool_parsing). The inside of a value is never changed; "" stays ""."""
        if isinstance(data, dict):
            return {k: (v.strip() if isinstance(v, str) else v) for k, v in data.items()}
        return data

    database_url: str = "sqlite:///./crm_saas.db"

    # --- PostgreSQL connection pool (ignored for SQLite — see app/core/database.py) ---
    db_pool_size: int = 5
    db_max_overflow: int = 5
    db_pool_recycle: int = 300
    # Every database round trip costs ~60-90 ms when the container and database sit in
    # different regions, so a ping on every checkout doubles small requests. Instead a
    # connection is only pinged when it has been idle longer than db_idle_ping_seconds
    # (when it is most likely to have been dropped). DB_POOL_PRE_PING=true restores the
    # old ping-on-every-checkout behaviour.
    db_pool_pre_ping: bool = False
    db_idle_ping_seconds: int = 60

    # --- Performance diagnostics ---
    # PERF_LOG=true logs one line per request: method, path, status, total ms, SQL query
    # count and SQL ms (no parameters, no bodies).
    perf_log: bool = False

    # --- Abandoned read requests (app/core/request_guard.py) ---
    # A GET/HEAD whose client disconnected stops at its next database query. One that is
    # still running after this many seconds is stopped the same way and answers 503.
    # 0 turns the time limit off (a disconnect still stops the request).
    read_request_timeout_seconds: float = 60

    # --- Build label shown by /health and the startup log ---
    # Set per release (e.g. the git commit or a date) so a deploy can be confirmed from
    # /health. Empty = the label written in app/main.py.
    build_tag: str = ""

    # --- Startup schema steps (create_all, enum/column fixes, backfills) ---
    # Each step costs several database round trips on every container start. Leave on
    # until `alembic upgrade head` runs as part of every deploy; then set false.
    run_startup_migrations: bool = True
    # Run the startup work (config summaries, DB round-trip log, the schema steps above,
    # seeding, the reminder sweep) in a background thread so the port opens at once and
    # /health answers immediately. false = the old behaviour: all of it runs before the
    # first request is served (useful locally on an empty database).
    startup_tasks_in_background: bool = True

    # --- One-off inline-upload -> stored-file conversion (app/services/file_migration_service.py) ---
    # Runs a full table scan across 8 models; off by default so it never runs implicitly
    # on every boot. Run explicitly via `python -m app.scripts.convert_inline_uploads`
    # instead, or set this to true only when an automatic run is actually wanted.
    convert_inline_uploads_on_startup: bool = False

    # --- Cloudflare R2 (S3-compatible) file storage — see app/core/r2.py ---
    # All empty by default: R2 is considered "configured" only when every one of these
    # is non-empty (see r2_configured below). Until then, file storage is unchanged
    # (bytes live in stored_files.data, exactly as today).
    r2_account_id: str = ""
    r2_access_key_id: str = ""
    r2_secret_access_key: str = ""
    r2_bucket_name: str = ""

    jwt_secret: str = "dev-insecure-secret-change-me"
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 30
    refresh_token_expire_days: int = 30

    # Free-trial length (days) applied at registration.
    trial_days: int = 7

    # Absolute base used to make *_url fields absolute in API responses
    # (https://api.example.com — no trailing slash needed either way, see
    # app.core.files.normalize_file_url). The database always keeps storing
    # the relative /files/{id} form regardless of this setting; only response
    # serialization reads it. Left blank, responses stay relative too (today's
    # behavior) — set it once the API is served from a stable public host.
    public_base_url: str = ""

    # Swagger/ReDoc/OpenAPI documentation exposure.
    # Set to true for local/development via .env (ENABLE_DOCS=true); false by default.
    enable_docs: bool = False

    cors_origins: str = "https://crm-saas.asynk.in"
    cors_origin_regex: str = r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$"

    # --- Google Sign-In & OAuth 2.0 Redirect ---
    google_client_id: str = ""
    google_client_secret: str = ""
    google_redirect_uri: str = "http://localhost:8000/auth/google/callback"
    frontend_url: str = "http://localhost:5173"

    # --- Sign in with Apple (POST /auth/apple) ---
    # The `aud` an Apple identity token must carry: the iOS app's bundle ID.
    apple_bundle_id: str = "com.beassuite.app"

    # --- Password reset ---
    reset_token_expire_minutes: int = 30
    # Front-end page that receives the ?token=... link from the reset email.
    frontend_reset_url: str = "http://localhost:8080/reset-password"
    # DEV ONLY: when true, /auth/forgot-password returns the raw token in the
    # response so the flow is testable without a mailbox. Never enable in prod.
    expose_reset_token: bool = False

    # --- SMTP (email delivery) ---
    # Leave smtp_host empty to run in "console" mode: emails are printed to the
    # server log instead of being sent (handy for local dev).
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = "CRM SaaS <no-reply@crm-saas.local>"
    smtp_use_tls: bool = True

    # --- Email delivery provider ---
    # "smtp" (default, the settings above) or an HTTPS API: "resend" / "brevo" -- which
    # needs no outbound SMTP port, useful where the host blocks or throttles them.
    email_provider: str = "smtp"
    email_api_key: str = ""
    # The From address for every provider, e.g. "Beas Suite <no-reply@beassuite.com>".
    # Empty = SMTP_FROM; an unset or *.local address falls back to SMTP_USER.
    email_from: str = ""

    # Push notifications (Firebase Cloud Messaging). Off unless explicitly enabled.
    # FIREBASE_SERVICE_ACCOUNT_JSON is the service-account key JSON (raw, or base64 of it),
    # supplied as a runtime secret -- never Application Default Credentials. FIREBASE_PROJECT_ID
    # is optional; when set it must match the key's project_id.
    push_notifications_enabled: bool = False
    firebase_service_account_json: str = ""
    firebase_project_id: str = ""

    # Follow-up reminders (in-app + push to the assigned salesperson). An in-process sweep
    # runs every FOLLOW_UP_REMINDER_INTERVAL_SECONDS; `python -m app.scripts.send_follow_up_reminders`
    # runs one sweep for an external cron. "Due" is sent from FOLLOW_UP_DUE_LEAD_MINUTES before
    # the due time; "overdue" once it is FOLLOW_UP_OVERDUE_AFTER_MINUTES past it. Overdue
    # follow-ups older than FOLLOW_UP_OVERDUE_LOOKBACK_DAYS are not reminded (no backlog flood).
    follow_up_reminders_enabled: bool = True
    follow_up_reminder_interval_seconds: int = 900  # 15 min: each sweep reads the DB
    follow_up_due_lead_minutes: int = 30
    follow_up_overdue_after_minutes: int = 60
    follow_up_overdue_lookback_days: int = 7

    super_admin_email: str = "superadmin@demo.com"
    # No default on purpose: a known password baked into source code would be
    # a working production credential for anyone who reads the repo. Set
    # SUPER_ADMIN_PASSWORD explicitly wherever a Super Admin actually needs to
    # be created — app.seed.seed_super_admin() refuses to seed one without it.
    super_admin_password: str = ""
    super_admin_name: str = "Ravi Malhotra"

    # Optional seed passwords — if unset, secure random passwords are generated at runtime.
    demo_admin_password: str = ""
    testing_user_password: str = ""

    # Seed the Super Admin (and demo firm) automatically on first startup.
    # Handy on hosts like Render where you can't easily run a one-off command.
    seed_on_startup: bool = False

    # --- Razorpay (SaaS plan payments, Phase 1 — TEST MODE) ---
    # All empty by default: online payment is only offered once every one of
    # these is set (see razorpay_configured below) — the manual Super Admin
    # upgrade-approval flow keeps working unconditionally either way. No
    # secret gets a real default, same reasoning as super_admin_password
    # above — a working credential baked into source would be live the
    # moment anyone read this file.
    razorpay_key_id: str = ""
    razorpay_key_secret: str = ""
    razorpay_webhook_secret: str = ""

    # --- Fernet Field-Level Encryption (Organization Payment Gateways) ---
    field_encryption_key: str = ""

    # --- Staff mobile OTP login (MSG91 SendOTP) ---
    # Empty by default: OTP login refuses to run (503) until both the AuthKey and the template
    # id are set -- same reasoning as the Razorpay secrets above. Rate limits are the agreed
    # fixed rules in app.services.rate_limit_service.
    msg91_auth_key: str = ""
    msg91_otp_template_id: str = ""  # MSG91 template id (OTP -> Templates), NOT the 19-digit DLT id
    msg91_otp_expiry_minutes: int = 10  # must match DLT text "valid for 10 minutes"

    # --- Customer WhatsApp: payment receipt + delivered-order invoice PDFs (MSG91 WhatsApp) ---
    # Off by default. Sends only when WHATSAPP_ENABLED is true AND the MSG91 AuthKey (shared
    # with OTP) and the WhatsApp number are set, and WhatsApp can download the PDF: R2 storage
    # (a presigned link) or PUBLIC_BASE_URL (https://<api>/files/{id}). Per firm it also needs the notifications.whatsapp_delivery
    # plan feature. Template body variables are listed in order, by name -- see
    # whatsapp_service.BODY_VALUES for the names that can be used.
    whatsapp_enabled: bool = False
    msg91_whatsapp_number: str = ""          # MSG91 integrated number, e.g. 917981182186
    msg91_wa_language: str = "en"
    msg91_wa_namespace: str = ""             # only if MSG91's template code sample includes one
    msg91_wa_invoice_template: str = "order_invoice_pdf"
    msg91_wa_invoice_body_vars: str = "customer_name,order_number,store_name,invoice_number"
    msg91_wa_receipt_template: str = "order_receipt_pdf"
    msg91_wa_receipt_body_vars: str = "customer_name,amount,order_number,order_date,store_name"
    # "Payment not completed" BILL (delivery app button, nothing collected). Empty = the bill
    # is not sent (a "skipped" row is recorded). Production name: delivery_payment_pending_bill.
    msg91_wa_bill_template: str = ""
    # Approved template order: {{1}} name, {{2}} order/invoice no., {{3}} company, {{4}} total, {{5}} balance due.
    msg91_wa_bill_body_vars: str = "customer_name,bill_number,store_name,order_total,balance_due"
    # DEV safety net (client points 1229, D): comma-separated phone numbers. When set and not
    # empty, customer WhatsApp goes ONLY to these numbers (normalised like the sender does);
    # every other send is recorded as "skipped". Empty / unset = no restriction (production).
    # A secret on dev (deploy_dev.ps1 -Secret WHATSAPP_TEST_ALLOWLIST); never in the repo.
    whatsapp_test_allowlist: str = ""
    # Invoices go out on WhatsApp only when a user presses Send (POST .../whatsapp/invoice).
    # True brings back the old automatic invoice send on delivery / pickup / invoicing.
    # Payment receipts are not affected by this setting.
    whatsapp_auto_send_invoices: bool = False

    # Request header carrying the real client IP when the app sits behind a proxy that
    # sets it (Cloudflare: CF-Connecting-IP). Empty = use the socket peer address. Only
    # set it when clients cannot reach the app without passing through that proxy.
    client_ip_header: str = ""

    @field_validator(
        "convert_inline_uploads_on_startup",
        "enable_docs",
        "expose_reset_token",
        "smtp_use_tls",
        "seed_on_startup",
        mode="before",
    )
    @classmethod
    def _validate_booleans(cls, v: object, info: ValidationInfo) -> bool:
        field_name = info.field_name or ""
        default = _BOOLEAN_DEFAULTS.get(field_name, False)
        return parse_bool_env(v, field_name, default)

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def field_encryption_configured(self) -> bool:
        """Returns True only when FIELD_ENCRYPTION_KEY is configured."""
        return bool(self.field_encryption_key)

    @property
    def r2_configured(self) -> bool:
        """R2 is only ever used once every one of these is set — never partially."""
        return bool(
            self.r2_account_id and self.r2_access_key_id
            and self.r2_secret_access_key and self.r2_bucket_name
        )

    @property
    def whatsapp_configured(self) -> bool:
        """Customer WhatsApp messages only go out once switched on and fully configured."""
        return bool(
            self.whatsapp_enabled
            and self.msg91_auth_key.strip()
            and self.msg91_whatsapp_number.strip()
            # a link WhatsApp can download the PDF from: R2 (presigned) or the public API host
            and (self.r2_configured or self.public_base_url.strip())
        )

    @property
    def msg91_configured(self) -> bool:
        """OTP login only ever runs once both the MSG91 AuthKey and the OTP template id are set."""
        return bool(self.msg91_auth_key.strip() and self.msg91_otp_template_id.strip())

    @property
    def razorpay_configured(self) -> bool:
        """Online payment is only ever offered once every one of these is set —
        never partially. Mirrors r2_configured above."""
        return bool(
            self.razorpay_key_id and self.razorpay_key_secret and self.razorpay_webhook_secret
        )

    @property
    def sqlalchemy_database_url(self) -> str:
        """Normalize the DB URL so managed-Postgres URLs work with psycopg3, and
        make a PlanetScale-style `sslrootcert=system` query value usable outside
        the specific Linux distros that actually keep a system CA bundle at the
        path libpq expects.

        - Render/Heroku hand out `postgres://` or `postgresql://` URLs, which
          SQLAlchemy maps to the (uninstalled) psycopg2 driver. Force psycopg3.
        - PlanetScale (and some other managed Postgres providers) hand out a
          connection string with `?sslmode=verify-full&sslrootcert=system` —
          `system` tells libpq to trust the OS's own CA bundle, which doesn't
          exist in every deployment environment. `certifi` ships a CA bundle
          that does, so `sslrootcert=system` specifically is rewritten to
          `certifi.where()`; every other query parameter (including
          `sslmode`, which must stay `verify-full`, never downgraded) is left
          exactly as given. A URL without that exact value is not touched.
        """
        url = self.database_url
        if url.startswith("postgres://"):
            url = "postgresql+psycopg://" + url[len("postgres://"):]
        elif url.startswith("postgresql://"):
            url = "postgresql+psycopg://" + url[len("postgresql://"):]
        elif not url.startswith("postgresql+psycopg://"):
            return url  # SQLite (or anything else) — nothing further to do

        parts = urlsplit(url)
        query = parse_qsl(parts.query, keep_blank_values=True)
        if not any(k == "sslrootcert" and v == "system" for k, v in query):
            return url
        query = [(k, certifi.where()) if k == "sslrootcert" and v == "system" else (k, v) for k, v in query]
        return urlunsplit(parts._replace(query=urlencode(query)))


settings = Settings()
