"""Security utilities: JWT, password hashing, and authentication dependencies."""

import asyncio
import base64
import os
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Final, TypeGuard

import bcrypt
from Crypto.Cipher import AES
from Crypto.Util.Padding import pad, unpad
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jose import JWTError, jwt

from app.config import get_settings
from app.core.domain.users import UserRole
from app.core.internal_contracts import AccessTokenClaims, AccessTokenPayload, RoleChecker
from app.dao import identity_dao, user_dao
from app.dao.projection_contracts import UserGenerationsProjection
from app.db.session import get_connection
from app.records.identity import IdentityRecord
from app.records.user import UserRecord

settings = get_settings()

# Bearer token scheme
security = HTTPBearer()

# Thread pool for CPU-intensive bcrypt operations (avoids blocking the event loop)
_bcrypt_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="bcrypt")
# Checks running or queued on the executor; only the event loop thread touches it.
_bcrypt_pending = 0
_BCRYPT_RETRY_AFTER_SECONDS: Final = 2


def hash_password(password: str) -> str:
    """Hash a password using bcrypt (sync, for use in background tasks)."""
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Verify a password against its hash (sync, for use in background tasks)."""
    return bcrypt.checkpw(plain_password.encode("utf-8"), hashed_password.encode("utf-8"))


async def _run_bcrypt[*Args, Result](work: Callable[[*Args], Result], *args: *Args) -> Result:
    """Run bcrypt work on the executor, refusing it at once with 503 when too many checks are already admitted.

    A check keeps its slot until its thread finishes, even when the caller is cancelled first, so abandoned checks
    never let the executor queue grow past the bound.
    """
    global _bcrypt_pending
    if _bcrypt_pending >= settings.BCRYPT_MAX_PENDING_CHECKS:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Authentication is busy. Try again shortly.",
            headers={"Retry-After": str(_BCRYPT_RETRY_AFTER_SECONDS)},
        )
    _bcrypt_pending += 1
    try:
        check = asyncio.get_running_loop().run_in_executor(_bcrypt_executor, work, *args)
    except BaseException:
        _bcrypt_pending -= 1
        raise
    check.add_done_callback(_release_bcrypt_slot)
    return await asyncio.shield(check)


def _release_bcrypt_slot[Result](check: asyncio.Future[Result]) -> None:
    global _bcrypt_pending
    _bcrypt_pending -= 1
    if not check.cancelled():
        _ = check.exception()  # A caller cancelled mid-check never reads the outcome; mark it retrieved.


async def hash_password_async(password: str) -> str:
    """Hash a password using bcrypt without blocking the event loop."""
    return await _run_bcrypt(hash_password, password)


async def verify_password_async(plain_password: str, hashed_password: str) -> bool:
    """Verify a password against its hash without blocking the event loop."""
    return await _run_bcrypt(verify_password, plain_password, hashed_password)


def encrypt_data(plaintext: str, key: str) -> str:
    """Encrypt a string using AES-256-CBC with the given key.

    Args:
        plaintext: The string to encrypt
        key: The encryption key (will be hashed to 32 bytes)

    Returns:
        Base64-encoded encrypted string with IV prefix
    """
    if not plaintext:
        return ""

    # Derive 32-byte key from the secret key
    key_bytes = key.encode("utf-8")
    # Use SHA-256 hash to get exactly 32 bytes for AES-256
    import hashlib

    aes_key = hashlib.sha256(key_bytes).digest()

    # Generate random 16-byte IV
    iv = os.urandom(16)

    # Create cipher and encrypt
    cipher = AES.new(aes_key, AES.MODE_CBC, iv)
    padded_data = pad(plaintext.encode("utf-8"), AES.block_size)
    encrypted = cipher.encrypt(padded_data)

    # Prepend IV to ciphertext and encode as base64
    return base64.b64encode(iv + encrypted).decode("utf-8")


def decrypt_data(ciphertext: str, key: str) -> str:
    """Decrypt a string encrypted with encrypt_data.

    Args:
        ciphertext: Base64-encoded encrypted string with IV prefix
        key: The encryption key (must match the key used for encryption)

    Returns:
        Decrypted plaintext string

    Raises:
        ValueError: If decryption fails (wrong key, corrupted data, etc.)
    """
    if not ciphertext:
        return ""

    try:
        # Decode base64
        raw = base64.b64decode(ciphertext)

        # Extract IV (first 16 bytes) and ciphertext
        iv = raw[:16]
        encrypted = raw[16:]

        # Derive key
        import hashlib

        aes_key = hashlib.sha256(key.encode("utf-8")).digest()

        # Decrypt
        cipher = AES.new(aes_key, AES.MODE_CBC, iv)
        padded_data = cipher.decrypt(encrypted)
        return unpad(padded_data, AES.block_size).decode("utf-8")
    except Exception as e:
        raise ValueError(f"Decryption failed: {e}") from e


def header_safe_key(key: str) -> str:
    """``key`` as a request header can carry it: without the characters nobody can see, and without spaces at its ends.

    A terminal or a chat puts line breaks, indents and zero-width spaces into a key that is copied from it. An HTTP
    client refuses such a header, and its error quotes the key. A space within a line stays, as in ``Basic <base64>``.
    """
    unwrapped = "".join(line.strip() for line in key.splitlines())
    return "".join(filter(str.isprintable, unwrapped)).strip()


async def create_access_token(
    user_id: str, role: str, expires_delta: timedelta | None = None, *, identity_id: uuid.UUID | None = None
) -> str:
    """Create a JWT access token with the revocation counters as the caller's connection reads them at this moment."""
    try:
        uid = uuid.UUID(user_id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token subject") from exc
    generations = await user_dao.get_mint_generations(uid, identity_id)
    if generations is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Identity not found")
    expire = datetime.now(UTC) + (expires_delta or timedelta(minutes=settings.JWT_ACCESS_TOKEN_EXPIRE_MINUTES))
    to_encode: AccessTokenClaims = {
        "sub": user_id,
        "role": role,
        "exp": expire,
        "gen": generations["auth_generation"],
        "mgen": generations["membership_generation"],
    }
    return str(jwt.encode(dict(to_encode), settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM))


def decode_access_token(token: str) -> AccessTokenPayload:
    """Decode and validate a JWT access token."""
    try:
        decoded = jwt.decode(token, settings.JWT_SECRET_KEY, algorithms=[settings.JWT_ALGORITHM])
    except JWTError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token",
        ) from None
    sub = decoded.get("sub")
    role = decoded.get("role")
    exp = decoded.get("exp")
    generation = decoded.get("gen")
    membership_generation: object = decoded.get("mgen") if "mgen" in decoded else 0
    if (
        not isinstance(sub, str)
        or not isinstance(role, str)
        or not isinstance(exp, int)
        or not _is_generation(generation)
        or not _is_generation(membership_generation)
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token",
        )
    return {"sub": sub, "role": role, "exp": exp, "gen": generation, "mgen": membership_generation}


def _is_generation(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


async def check_token_generation(identity_id: uuid.UUID, claimed: int) -> None:
    generation = await identity_dao.get_auth_generation(identity_id)
    if generation is None or generation != claimed:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or revoked token")


def _require_generations(generations: UserGenerationsProjection | None, *, auth: int, membership: int) -> None:
    """Refuse unless both counters, read from SQL, equal the claimed ones; ``None`` means the membership lost the identity."""
    if (
        generations is None
        or generations["auth_generation"] != auth
        or generations["membership_generation"] != membership
    ):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or revoked token")


async def check_generations(user_id: uuid.UUID, identity_id: uuid.UUID, *, auth: int, membership: int) -> None:
    """Compare both claimed generations with one SQL statement on every call; the session snapshot carries neither."""
    _require_generations(await user_dao.get_generations(user_id, identity_id), auth=auth, membership=membership)


PASSWORD_CHANGE_REQUIRED_DETAIL: dict[str, object] = {
    "must_change_password": True,
    "message": "Password change required before continuing.",
}


async def load_identity_for_password(identity_id: uuid.UUID | None) -> IdentityRecord | None:
    """Load identity from SQL. Never use a session-cache snapshot for password verify."""
    if identity_id is None:
        return None
    return await identity_dao.get(identity_id)


def raise_if_password_change_required(user: UserRecord) -> None:
    """Raise 403 when the identity still requires a password change after first login."""
    if getattr(user, "must_change_password", False):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=dict(PASSWORD_CHANGE_REQUIRED_DETAIL),
        )


async def load_user_from_access_token(
    token: str,
    *,
    require_active: bool = True,
    enforce_password_change: bool = True,
    fresh: bool = False,
) -> UserRecord:
    """Resolve a JWT to a user with identity loaded (shared by REST deps, WS, file download)."""
    payload = decode_access_token(token)
    user_id = payload.get("sub")
    if not user_id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")

    try:
        uid = uuid.UUID(str(user_id))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token") from exc

    if fresh or get_connection() is not None:
        principal = await user_dao.get_bearer_principal(uid, fresh=fresh)
        user = _require_principal(
            None if principal is None else principal.user,
            require_active=require_active,
            enforce_password_change=False,
            fresh=fresh,
        )
        generations = None if principal is None else principal.generations
    else:
        # A shared snapshot load may have started before a revocation, so the counters are read on their own.
        user = await load_user_principal(uid, require_active=require_active, enforce_password_change=False)
        generations = None if user.identity_id is None else await user_dao.get_generations(user.id, user.identity_id)
    if user.identity_id is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Identity not found")
    _require_generations(generations, auth=payload["gen"], membership=payload["mgen"])
    if enforce_password_change:
        raise_if_password_change_required(user)
    return user


def _require_principal(
    user: UserRecord | None, *, require_active: bool, enforce_password_change: bool, fresh: bool
) -> UserRecord:
    """The checks every principal load shares, in order: found, active, an active identity when fresh, no password change."""
    if not user:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found or inactive")
    if require_active and not user.is_active:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found or inactive")
    if fresh and user.identity is not None and not user.identity.is_active:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Identity is inactive")
    if enforce_password_change:
        raise_if_password_change_required(user)
    return user


def require_identity(user: UserRecord) -> IdentityRecord:
    """The identity a principal's generations are counted on; 401 when its membership has none."""
    if user.identity is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Identity unavailable")
    return user.identity


async def load_user_principal(
    uid: uuid.UUID,
    *,
    require_active: bool = True,
    enforce_password_change: bool = True,
    fresh: bool = False,
) -> UserRecord:
    """Load current membership and identity independently of credential transport."""
    user = await user_dao.get_with_identity(uid, fresh=True) if fresh else await user_dao.get_with_identity(uid)
    return _require_principal(
        user, require_active=require_active, enforce_password_change=enforce_password_change, fresh=fresh
    )


async def load_user_principal_with_generations(uid: uuid.UUID, *, auth: int, membership: int) -> UserRecord:
    """Load a chat socket's fresh principal and compare its claimed generations, all from one SQL statement.

    The checks of ``load_user_principal(uid, fresh=True)`` run first and then those of ``check_generations``, in that
    order, on the facts of that one read: an inactive user or identity and a pending password change refuse before either
    counter is compared. Nothing is cached, and no counter is put on the returned record.
    """
    principal = await user_dao.get_fresh_principal(uid)
    user = _require_principal(
        None if principal is None else principal.user, require_active=True, enforce_password_change=True, fresh=True
    )
    _ = require_identity(user)
    _require_generations(None if principal is None else principal.generations, auth=auth, membership=membership)
    return user


async def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(security),
) -> UserRecord:
    """Dependency to get the current authenticated and active user."""
    return await load_user_from_access_token(
        credentials.credentials,
        require_active=True,
        enforce_password_change=True,
    )


async def get_authenticated_user(
    credentials: HTTPAuthorizationCredentials = Depends(security),
) -> UserRecord:
    """Dependency to get the current authenticated user (even if not active yet).

    Unlike ``get_current_user``, this allows inactive users and users who still
    must change their password (used by /auth/me and password-change routes only).
    """
    return await load_user_from_access_token(
        credentials.credentials,
        require_active=False,
        enforce_password_change=False,
    )


async def get_current_admin(current_user: UserRecord = Depends(get_current_user)) -> UserRecord:
    """Dependency to require admin role (platform_admin or org_admin)."""
    identity_is_platform_admin = bool(getattr(getattr(current_user, "identity", None), "is_platform_admin", False))
    if current_user.role not in (UserRole.PLATFORM_ADMIN, UserRole.ORG_ADMIN) and not identity_is_platform_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin access required")
    return current_user


# Role hierarchy: higher index = more privileges
ROLE_HIERARCHY: Final = (UserRole.MEMBER, UserRole.AGENT_ADMIN, UserRole.ORG_ADMIN, UserRole.PLATFORM_ADMIN)


def require_role(*allowed_roles: UserRole) -> RoleChecker:
    """Factory to create a dependency that checks if the user has one of the allowed roles.

    Usage:
        @router.post("/", dependencies=[Depends(require_role(UserRole.ORG_ADMIN, UserRole.PLATFORM_ADMIN))])
        async def my_endpoint(...):
    """

    async def _check(current_user: UserRecord = Depends(get_current_user)) -> UserRecord:
        identity_is_platform_admin = bool(getattr(getattr(current_user, "identity", None), "is_platform_admin", False))
        if current_user.role not in allowed_roles and not (
            UserRole.PLATFORM_ADMIN in allowed_roles and identity_is_platform_admin
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"One of the following roles is required: {', '.join(allowed_roles)}",
            )
        return current_user

    return _check
