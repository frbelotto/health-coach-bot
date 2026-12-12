from __future__ import annotations

from cryptography.fernet import Fernet

TEST_FERNET_KEY: str = Fernet.generate_key().decode("utf-8")
