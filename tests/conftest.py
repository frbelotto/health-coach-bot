from __future__ import annotations

from cryptography.fernet import Fernet

from app.ai.providers import AllowedProvider, UserLLMConfig

TEST_FERNET_KEY: str = Fernet.generate_key().decode("utf-8")
TEST_LLM_CONFIG: UserLLMConfig = UserLLMConfig.from_preset(
    AllowedProvider.GOOGLE,
    "AIzaTestFakeKey1234567890",
)
