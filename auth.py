"""
Simple password auth with PBKDF2 hashing.
Password stored in .env as APP_PASSWORD (plaintext) or APP_PASSWORD_HASH (hashed).
"""
import hashlib, os, re
from pathlib import Path


ENV_FILE = Path(__file__).parent / ".env"


def _hash(password: str, salt: str) -> str:
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 200_000)
    return dk.hex()


def hash_password(password: str) -> str:
    salt = os.urandom(16).hex()
    return f"{salt}:{_hash(password, salt)}"


def verify_password(password: str) -> bool:
    stored_hash = os.environ.get("APP_PASSWORD_HASH", "")
    if stored_hash:
        try:
            salt, dk_hex = stored_hash.split(":", 1)
            return _hash(password, salt) == dk_hex
        except ValueError:
            return False
    # Fallback: plaintext comparison (initial setup only)
    plain = os.environ.get("APP_PASSWORD", "")
    return plain and password == plain


def update_password(new_password: str) -> None:
    new_hash = hash_password(new_password)
    # Update os.environ immediately so no restart needed
    os.environ["APP_PASSWORD_HASH"] = new_hash
    os.environ.pop("APP_PASSWORD", None)

    # Update .env file
    if ENV_FILE.exists():
        text = ENV_FILE.read_text(encoding="utf-8")
    else:
        text = ""

    # Remove old APP_PASSWORD and APP_PASSWORD_HASH lines
    lines = [l for l in text.splitlines() if not re.match(r"^APP_PASSWORD(_HASH)?=", l)]
    lines.append(f"APP_PASSWORD_HASH={new_hash}")
    ENV_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
