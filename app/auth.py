import os
import secrets
import logging
from datetime import datetime, timedelta, timezone
from dotenv import load_dotenv
from jose import jwt, JWTError
from passlib.context import CryptContext
import pyotp

load_dotenv("/data/.env") if os.path.exists("/data/.env") else None
load_dotenv()

logger = logging.getLogger("auth")
pwd_context = CryptContext(schemes=["pbkdf2_sha256"], deprecated="auto")

WEB_USERNAME = os.getenv("WEB_USERNAME", "admin")
WEB_PASSWORD = os.getenv("WEB_PASSWORD", "")
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 480
TEMP_TOKEN_EXPIRE_MINUTES = 5
TOTP_SECRET_FILE = "/data/.totp_secret"
PASSWORD_HASH_FILE = "/data/.password_hash"
SECRET_KEY_FILE = "/data/.secret_key"

def _get_secret_key():
    if os.path.exists(SECRET_KEY_FILE):
        with open(SECRET_KEY_FILE) as f:
            return f.read().strip()
    key = secrets.token_hex(32)
    os.makedirs(os.path.dirname(SECRET_KEY_FILE), exist_ok=True)
    with open(SECRET_KEY_FILE, "w") as f:
        f.write(key)
    return key

SECRET_KEY = _get_secret_key()

def _load_or_create_password_hash():
    if os.path.exists(PASSWORD_HASH_FILE):
        with open(PASSWORD_HASH_FILE) as f:
            return f.read().strip()
    if not WEB_PASSWORD:
        logger.warning("WEB_PASSWORD not set in .env")
        return None
    h = pwd_context.hash(WEB_PASSWORD)
    os.makedirs(os.path.dirname(PASSWORD_HASH_FILE), exist_ok=True)
    with open(PASSWORD_HASH_FILE, "w") as f:
        f.write(h)
    return h

_password_hash = None

def get_password_hash():
    global _password_hash
    if _password_hash is None:
        _password_hash = _load_or_create_password_hash()
    return _password_hash

def verify_password(password: str) -> bool:
    h = get_password_hash()
    if not h:
        return False
    return pwd_context.verify(password, h)

def get_totp_secret():
    if os.path.exists(TOTP_SECRET_FILE):
        with open(TOTP_SECRET_FILE) as f:
            return f.read().strip()
    return None

def save_totp_secret(secret: str):
    os.makedirs(os.path.dirname(TOTP_SECRET_FILE), exist_ok=True)
    with open(TOTP_SECRET_FILE, "w") as f:
        f.write(secret)

def generate_totp_secret():
    return pyotp.random_base32()

def get_totp_provisioning_uri(secret: str):
    return pyotp.totp.TOTP(secret).provisioning_uri(
        name=WEB_USERNAME, issuer_name="RDS Backup Manager"
    )

def verify_totp(code: str) -> bool:
    secret = get_totp_secret()
    if not secret:
        return False
    return pyotp.TOTP(secret).verify(code)

def create_token(data: dict, expires_delta: timedelta = None):
    to_encode = data.copy()
    expire = datetime.now(timezone.utc) + (expires_delta or timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES))
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)

def verify_token(token: str) -> dict | None:
    try:
        return jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
    except JWTError:
        return None
