"""The one password rule for every place a user chooses a password: registration
(email or Google), reset-password and change-password.

Kept simple on purpose:
- 8 to 128 characters;
- no leading or trailing spaces (rejected, never silently trimmed, so the password the
  user typed is exactly the one that works at login);
- at least one letter and at least one digit (so "12345678" and eight spaces fail).

Login does not apply it: accounts created before the rule keep signing in.
"""

PASSWORD_MIN_LENGTH = 8
PASSWORD_MAX_LENGTH = 128


def validate_new_password(password: str) -> str:
    """Return the password unchanged, or raise ValueError with a message for the user."""
    if len(password) < PASSWORD_MIN_LENGTH:
        raise ValueError(f"Password must be at least {PASSWORD_MIN_LENGTH} characters long")
    if len(password) > PASSWORD_MAX_LENGTH:
        raise ValueError(f"Password must be at most {PASSWORD_MAX_LENGTH} characters long")
    if not password.strip():
        raise ValueError("Password cannot be only spaces")
    if password != password.strip():
        raise ValueError("Password cannot start or end with a space")
    if not any(ch.isalpha() for ch in password):
        raise ValueError("Password must contain at least one letter")
    if not any(ch.isdigit() for ch in password):
        raise ValueError("Password must contain at least one number")
    return password
