"""The stored password of seeded test users."""

from typing import Final

import bcrypt

# The hash of "qa-password" at cost 4, the lowest bcrypt accepts. The cost is part of the hash, so sign-in still works.
SEEDED_PASSWORD_HASH: Final = bcrypt.hashpw(b"qa-password", bcrypt.gensalt(rounds=4)).decode("utf-8")
