"""Encryption of secrets stored in the database.

The key lives outside of the database: in MOVER_SECRET_KEY, or in secret.key next to
the database file. A copy of the database alone is therefore not enough to read them.
"""
import base64
import hashlib
import os

from cryptography.fernet import Fernet, InvalidToken

PREFIX = "enc1:"
_fernet = None


def key_path():
    return os.path.join(os.path.dirname(os.getenv("MOVER_DB_PATH", "/data/mover.db")), "secret.key")


def _load():
    global _fernet
    if _fernet:
        return _fernet
    own = os.getenv("MOVER_SECRET_KEY", "").strip()
    if own:
        key = base64.urlsafe_b64encode(hashlib.sha256(own.encode()).digest())
    else:
        path = key_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        try:
            with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
                f.write(Fernet.generate_key()); f.flush(); os.fsync(f.fileno())
        except FileExistsError:
            pass
        with open(path, "rb") as f:
            key = f.read().strip()
    _fernet = Fernet(key)  # a damaged key file stops DSM instead of silently replacing the key
    return _fernet


def seal(text):
    text = str(text or "")
    return text if not text or text.startswith(PREFIX) else PREFIX + _load().encrypt(text.encode()).decode()


def unseal(text):
    """Values from before encryption are returned as they are; unreadable ones count as not set."""
    text = str(text or "")
    if not text.startswith(PREFIX):
        return text
    try:
        return _load().decrypt(text[len(PREFIX):].encode()).decode()
    except InvalidToken:
        print("DSM: uložený údaj nejde rozšifrovat, chybí původní secret.key. Zadej ho v Nastavení znovu.")
        return ""
