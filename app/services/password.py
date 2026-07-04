"""Password hashing utilities.

Uses the bcrypt package directly — passlib 1.7.4 is incompatible with
bcrypt >= 4.1 (removed __about__, stricter 72-byte limit)."""
import bcrypt


def hash_password(plain: str) -> str:
    # bcrypt only reads the first 72 bytes of a password
    return bcrypt.hashpw(plain.encode("utf-8")[:72], bcrypt.gensalt()).decode("ascii")


def verify_password(plain: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(plain.encode("utf-8")[:72], hashed.encode("ascii"))
    except Exception:
        return False
