"""
NanaBill BYO Paystack Security Vault.

Security invariants:
1. Every business's Paystack Secret Key is Fernet-encrypted at rest in PostgreSQL
   using a dedicated purpose-salted key derived from DJANGO_SECRET_KEY (or an
   optional PAYSTACK_KEY_ENCRYPTION_KEY env var).
2. Plaintext secret keys are NEVER persisted in PostgreSQL, NEVER returned in
   HTML templates, and NEVER logged.
3. Live/Test mode mismatches (e.g. pk_live_ paired with sk_test_) are rejected
   server-side before saving.
"""
import base64
import hashlib
import re
import secrets

from django.conf import settings

PUBLIC_KEY_RE = re.compile(r'^pk_(?:live|test)_[A-Za-z0-9]{16,120}$')
SECRET_KEY_RE = re.compile(r'^sk_(?:live|test)_[A-Za-z0-9]{16,120}$')


def _get_paystack_fernet():
    try:
        from cryptography.fernet import Fernet
    except ImportError as exc:
        raise RuntimeError(
            "The 'cryptography' package is required to encrypt Paystack secret keys. "
            "Install it with: pip install cryptography"
        ) from exc

    explicit_key = (getattr(settings, 'PAYSTACK_KEY_ENCRYPTION_KEY', '') or '').strip()
    if explicit_key:
        return Fernet(explicit_key.encode('utf-8'))

    secret_material = (getattr(settings, 'SECRET_KEY', '') or '').encode('utf-8')
    if not secret_material:
        raise RuntimeError("DJANGO_SECRET_KEY must be set to encrypt Paystack keys.")

    derived_32 = hashlib.sha256(b"nanabill-paystack-secret-v1:" + secret_material).digest()
    return Fernet(base64.urlsafe_b64encode(derived_32))


def encrypt_paystack_secret(raw_secret):
    clean = (raw_secret or '').strip()
    if not clean:
        return None
    return _get_paystack_fernet().encrypt(clean.encode('utf-8')).decode('utf-8')


def decrypt_paystack_secret(encrypted_blob):
    blob = (encrypted_blob or '').strip()
    if not blob:
        return ''
    try:
        return _get_paystack_fernet().decrypt(blob.encode('utf-8')).decode('utf-8')
    except Exception:
        return ''


def mask_paystack_secret(raw_secret):
    clean = (raw_secret or '').strip()
    if len(clean) < 12:
        return ''
    prefix = clean[:8]  # 'sk_live_' or 'sk_test_'
    return f"{prefix}••••{clean[-4:]}"


def generate_vault_webhook_token():
    return secrets.token_urlsafe(24)


def validate_paystack_key_pair(public_key, secret_key):
    """
    Validates Paystack public and secret key formats and ensures both belong
    to the exact same environment (Live+Live or Test+Test).
    Returns (ok, mode_or_empty, error_message).
    """
    pk = (public_key or '').strip()
    sk = (secret_key or '').strip()

    if not PUBLIC_KEY_RE.match(pk):
        return False, '', "Invalid Paystack Public Key format (must start with pk_live_ or pk_test_)."
    if not SECRET_KEY_RE.match(sk):
        return False, '', "Invalid Paystack Secret Key format (must start with sk_live_ or sk_test_)."

    pk_mode = 'LIVE' if pk.startswith('pk_live_') else 'TEST'
    sk_mode = 'LIVE' if sk.startswith('sk_live_') else 'TEST'
    if pk_mode != sk_mode:
        return False, '', (
            f"Key mode mismatch: Public Key is {pk_mode} ({pk[:8]}...) while Secret Key is {sk_mode} ({sk[:8]}...). "
            f"Both keys must be from the same Paystack environment."
        )

    return True, pk_mode, ''