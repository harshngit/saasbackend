import hashlib
import logging
import secrets
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, update as sa_update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import is_duplicate_email_error
from app.core.security import as_utc, create_access_token, create_refresh_token, hash_password
from app.models import OAuthExchangeTicket, OAuthRegistrationTicket, Organization, RefreshToken, User, UserRole
from app.schemas.auth import AuthResponse, TokenPair
from app.services import notification_service, org_service, role_service

logger = logging.getLogger("crm.auth")

# Registration tickets give a real user time to fill in a form; exchange
# tickets only ever hand off a redirect, so they stay short-lived (60s).
REGISTRATION_TICKET_TTL = timedelta(minutes=30)


class RegistrationError(Exception):
    """Raised by register_organization when the request cannot be fulfilled."""

    def __init__(self, message: str, status_code: int = 409) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def issue_tokens(db: Session, user: User) -> TokenPair:
    """Create an access/refresh pair and persist the refresh token hash for revocation.

    Every sign-in (password, Google, phone OTP, registration) ends here, so this is also
    where `last_login` is stamped. A token refresh does not come through here.
    """
    access = create_access_token(user.id, user.effective_system_role, user.organization_id)
    refresh = create_refresh_token(user.id)
    stamp_last_login(db, user)

    db.add(
        RefreshToken(
            user_id=user.id,
            token_hash=_hash_token(refresh),
            expires_at=datetime.now(timezone.utc) + timedelta(days=settings.refresh_token_expire_days),
        )
    )
    db.commit()
    return TokenPair(access_token=access, refresh_token=refresh)


LAST_LOGIN_LOCK_TIMEOUT = "2s"


def stamp_last_login(db: Session, user: User) -> None:
    """Set users.last_login -- but never let it hold up a sign-in. It is the only write
    to the user's own row on sign-in, so if another transaction holds that row (one left
    idle in a transaction, a long update) the UPDATE would wait for as long as that lasts.
    It runs in a savepoint with a short lock timeout; on timeout the stamp is skipped and
    the sign-in carries on."""
    from sqlalchemy import text
    from sqlalchemy.exc import OperationalError

    now = datetime.now(timezone.utc)
    try:
        with db.begin_nested():
            if db.get_bind().dialect.name == "postgresql":
                db.execute(text("SELECT set_config('lock_timeout', :t, true)"), {"t": LAST_LOGIN_LOCK_TIMEOUT})
            user.last_login = now
            db.flush()
    except OperationalError:
        logger.warning("last_login not stamped for user %s: the row is locked by another transaction", user.id)


def get_active_refresh(db: Session, token: str) -> RefreshToken | None:
    """Return the stored refresh-token record if it exists, is unrevoked, and unexpired."""
    record = db.query(RefreshToken).filter(RefreshToken.token_hash == _hash_token(token)).first()
    if record is None or record.revoked:
        return None
    if as_utc(record.expires_at) < datetime.now(timezone.utc):
        return None
    return record


def revoke_refresh(db: Session, token: str) -> bool:
    record = db.query(RefreshToken).filter(RefreshToken.token_hash == _hash_token(token)).first()
    if record is None or record.revoked:
        return False
    record.revoked = True
    db.commit()
    return True


def create_exchange_ticket(db: Session, user_id: str) -> str:
    """Generate a short-lived (60s), single-use exchange ticket for OAuth redirect token hand-off."""
    raw_ticket = secrets.token_urlsafe(32)
    ticket_hash = _hash_token(raw_ticket)
    ticket = OAuthExchangeTicket(
        user_id=user_id,
        ticket_hash=ticket_hash,
        expires_at=datetime.now(timezone.utc) + timedelta(seconds=60),
        used=False,
    )
    db.add(ticket)
    db.commit()
    return raw_ticket


def consume_exchange_ticket(db: Session, code: str) -> User | None:
    """Validate, expire, and atomically consume an OAuth exchange ticket. Returns User if valid.

    The used=False -> used=True flip is a single UPDATE...WHERE statement, so at
    most one of any concurrent duplicate requests can ever have rowcount==1 — a
    plain SELECT-then-UPDATE would let two racing requests both see used=False
    and both proceed.
    """
    ticket_hash = _hash_token(code)
    result = db.execute(
        sa_update(OAuthExchangeTicket)
        .where(OAuthExchangeTicket.ticket_hash == ticket_hash, OAuthExchangeTicket.used.is_(False))
        .values(used=True)
    )
    db.commit()
    if result.rowcount != 1:
        return None
    ticket = db.query(OAuthExchangeTicket).filter(OAuthExchangeTicket.ticket_hash == ticket_hash).first()
    if ticket is None or as_utc(ticket.expires_at) < datetime.now(timezone.utc):
        return None
    return db.get(User, ticket.user_id)


def create_registration_ticket(
    db: Session, *, google_sub: str, google_email: str, google_name: str | None, provider: str = "google"
) -> str:
    """Generate a 30-minute, single-use registration ticket for a verified Google
    identity that has no matching CRM user yet. Only a SHA-256 hash is stored —
    the raw code is returned once, to the client, and never persisted.

    provider="apple" (POST /auth/apple): google_sub / google_email / google_name then
    hold the verified Apple sub, email and name, and completion links users.apple_sub."""
    raw_ticket = secrets.token_urlsafe(32)
    ticket = OAuthRegistrationTicket(
        ticket_hash=_hash_token(raw_ticket),
        google_sub=google_sub,
        google_email=google_email,
        google_name=google_name,
        provider=provider,
        expires_at=datetime.now(timezone.utc) + REGISTRATION_TICKET_TTL,
        used=False,
    )
    db.add(ticket)
    db.commit()
    return raw_ticket


def peek_registration_ticket(db: Session, code: str) -> OAuthRegistrationTicket | None:
    """Look up a registration ticket WITHOUT consuming it, for prefill purposes.

    Safe to call repeatedly (page reloads) within the ticket's validity window.
    """
    ticket_hash = _hash_token(code)
    ticket = (
        db.query(OAuthRegistrationTicket)
        .filter(OAuthRegistrationTicket.ticket_hash == ticket_hash)
        .first()
    )
    if ticket is None or ticket.used:
        return None
    if as_utc(ticket.expires_at) < datetime.now(timezone.utc):
        return None
    return ticket


def consume_registration_ticket(db: Session, code: str) -> OAuthRegistrationTicket | None:
    """Atomically consume a registration ticket (single-use), mirroring
    consume_exchange_ticket's UPDATE...WHERE used=False race protection."""
    ticket_hash = _hash_token(code)
    result = db.execute(
        sa_update(OAuthRegistrationTicket)
        .where(OAuthRegistrationTicket.ticket_hash == ticket_hash, OAuthRegistrationTicket.used.is_(False))
        .values(used=True)
    )
    db.commit()
    if result.rowcount != 1:
        return None
    ticket = (
        db.query(OAuthRegistrationTicket)
        .filter(OAuthRegistrationTicket.ticket_hash == ticket_hash)
        .first()
    )
    if ticket is None or as_utc(ticket.expires_at) < datetime.now(timezone.utc):
        return None
    return ticket


def register_organization(
    db: Session,
    *,
    email: str,
    organization_name: str,
    admin_name: str,
    password: str,
    business_type: str | None = None,
    gst_number: str | None = None,
    pan_number: str | None = None,
    address: str | None = None,
    phone: str | None = None,
    financial_year: str | None = None,
    logo_url: str | None = None,
    google_id: str | None = None,
    apple_sub: str | None = None,
) -> User:
    """Create a new Organization + its owner Admin, start the 7-day trial, and
    seed the firm's default roles. The single place both password
    self-registration (POST /auth/register) and Google registration completion
    (POST /auth/google/complete-registration) create a firm, so the two paths
    can never implement organization/admin/trial/role creation differently.

    `google_id` is the verified Google `sub` for a Google-originated
    registration, or None for a password-only one — it is never anything else
    Google supplied (name/email only shape the request's other fields).

    `email` is normalized (stripped + lowercased) so the platform-wide
    uniqueness rule ("one email = one CRM user") holds regardless of casing —
    matching how Google-verified emails already arrive lowercased, and
    checked case-insensitively so this catches a case-variant duplicate even
    on a database where the DB-level unique index hasn't been created yet.
    """
    email = email.strip().lower()
    existing = db.query(User).filter(func.lower(User.email) == email).first()
    if existing is not None:
        raise RegistrationError("Email already registered")

    org = Organization(
        name=organization_name,
        business_type=business_type,
        gst_number=gst_number,
        pan_number=pan_number,
        address=address,
        email=email,
        phone=phone,
        financial_year=financial_year,
        logo_url=logo_url,
    )
    org_service.start_trial(db, org)  # status=trial, default plan, trial_ends_at=now+7d
    db.add(org)
    db.flush()  # assign org.id before creating the user

    admin = User(
        organization_id=org.id,
        name=admin_name,
        email=email,
        phone=phone,
        password_hash=hash_password(password),
        role=UserRole.ADMIN,
        system_role="admin",
        google_id=google_id,
        apple_sub=apple_sub,
    )
    db.add(admin)
    try:
        db.commit()
    except IntegrityError as exc:
        # Lost a race for the same email: nothing (firm or account) was saved.
        db.rollback()
        if is_duplicate_email_error(exc):
            raise RegistrationError("Email already registered") from None
        if apple_sub and "apple_sub" in str(getattr(exc, "orig", exc)).lower():
            raise RegistrationError("This Apple ID is already linked to an account") from None
        raise
    db.refresh(admin)

    # Auto-seed the 3 default roles (Sales Officer / Delivery Partner / Accountant).
    role_service.seed_default_roles(db, org.id)

    # Tell the platform team. The firm already exists: a failure here is logged, never raised.
    try:
        notification_service.notify_organization_created(db, org)
        db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()
        logger.exception("New-organization notification failed for %s", org.id)

    return admin


def build_auth_response(user: User, tokens: TokenPair) -> AuthResponse:
    return AuthResponse(user=user, organization=user.organization, tokens=tokens)

