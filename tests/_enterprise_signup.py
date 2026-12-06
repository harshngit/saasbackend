"""Opt-in test helper: firms created by POST /auth/register start on the Enterprise plan.

A new firm starts on the trial / default plan (1 user, no Roles, Leads, Quotations ...). Many
older suites register a firm and then add staff or use those modules, and fail with
PLAN_LIMIT_REACHED / PLAN_FEATURE_NOT_AVAILABLE -- a fixture problem, not an app bug.

Use in a test file (after the sys.path line):

    import _enterprise_signup  # noqa: E402
    ENTERPRISE_SIGNUPS = True
    _enterprise_signup.on()

tests/conftest.py turns it off before every other module is collected and on/off per test by
the module's ENTERPRISE_SIGNUPS flag, so it never leaks into suites that test plan limits.
The firm keeps its trial status; only plan_id changes."""

from app.services import org_service

_original_start_trial = org_service.start_trial


def _start_trial_on_enterprise(db, org) -> None:  # noqa: ANN001
    _original_start_trial(db, org)
    from app.models import Plan
    plan = db.query(Plan).filter(Plan.name == "Enterprise").first()
    if plan is not None:
        org.plan_id = plan.id


def on() -> None:
    org_service.start_trial = _start_trial_on_enterprise


def off() -> None:
    org_service.start_trial = _original_start_trial
