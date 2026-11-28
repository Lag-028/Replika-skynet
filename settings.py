"""Настройки окружения и отображаемые имена операторов."""

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv

from transcripts import GIGAAM_MODEL

ROOT = Path(__file__).resolve().parent
OPERATORS = {
    "op_01": "Алина Смирнова",
    "op_02": "Илья Волков",
}


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    demo: bool = True
    session_secret: str = ""
    manager_password: str = ""
    operator_passwords: dict[str, str] = field(default_factory=dict)
    secure_cookie: bool = False
    llm_base_url: str = "https://ai.api.cloud.yandex.net/v1"
    llm_key: str = ""
    llm_model: str = ""
    llm_project: str = ""
    asr_model: str = GIGAAM_MODEL
    asr_cache: str = ""
    seed_demo: bool = False

    @classmethod
    def from_env(cls):
        load_dotenv(ROOT / ".env")
        demo = os.getenv("SKYNET_DEMO", "1") == "1"
        secret = os.getenv("SKYNET_SESSION_SECRET", "")
        manager_password = os.getenv("SKYNET_MANAGER_PASSWORD", "")
        passwords = json.loads(os.getenv("SKYNET_OPERATOR_PASSWORDS", "{}"))
        if not isinstance(passwords, dict) or any(
            operator not in OPERATORS or not isinstance(password, str) or not password
            for operator, password in passwords.items()
        ):
            raise ValueError("SKYNET_OPERATOR_PASSWORDS должен сопоставлять ID операторов и пароли.")
        if not demo and (len(secret) < 32 or not manager_password or not passwords):
            raise ValueError(
                "Для рабочего режима задайте SKYNET_SESSION_SECRET (от 32 символов), "
                "SKYNET_MANAGER_PASSWORD и SKYNET_OPERATOR_PASSWORDS."
            )
        folder = os.getenv("OPENAI_PROJECT_ID", "").strip()
        model = os.getenv("LLM_MODEL", "").strip()
        if folder and not model:
            model = f"gpt://{folder}/aliceai-llm"
        if not folder and model.startswith("gpt://"):
            folder = urlparse(model).netloc
        data_dir = Path(os.getenv("SKYNET_DATA_DIR") or ("data-demo" if demo else "data"))
        return cls(
            data_dir=ROOT / data_dir,
            demo=demo,
            session_secret=secret,
            manager_password=manager_password,
            operator_passwords=passwords,
            secure_cookie=os.getenv("SKYNET_SECURE_COOKIE") == "1",
            llm_base_url=os.getenv("LLM_BASE_URL", "https://ai.api.cloud.yandex.net/v1"),
            llm_key=os.getenv("LLM_API_KEY", "").strip(),
            llm_model=model,
            llm_project=folder,
            asr_model=os.getenv("SKYNET_ASR_MODEL", "").strip() or GIGAAM_MODEL,
            asr_cache=os.getenv("SKYNET_ASR_CACHE", ""),
            seed_demo=os.getenv("SKYNET_SEED_DEMO", "0") == "1",
        )

    @property
    def llm_ready(self):
        return bool(self.llm_key and self.llm_model)
