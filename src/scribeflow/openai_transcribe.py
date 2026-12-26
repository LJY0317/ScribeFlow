"""OpenAI prerecorded speech adapter; no Drive credentials."""

from pathlib import Path

from .credentials import get_api_key
from .provenance import provider_observations


def is_configured() -> bool:
    return bool(get_api_key())


def create_client():
    from openai import OpenAI
    key = get_api_key()
    if not key:
        raise RuntimeError(
            "API 키가 없습니다. macOS에서는 'scribeflow auth set' 명령으로 "
            "키체인에 저장하거나 OPENAI_API_KEY 환경변수를 설정하세요."
        )
    return OpenAI(api_key=key, max_retries=0)


def transcribe_chunk(client, audio: Path, *, model: str, language: str, keywords: tuple[str, ...],
                     prompt: str = "", detail: str = "plain", chunk_index: int = 1,
                     observations: dict | None = None):
    payload = {"model": model}
    if language != "auto":
        payload["languages"] = [language]
    if keywords:
        payload["keywords"] = list(keywords)
    if prompt:
        payload["prompt"] = prompt
    with audio.open("rb") as file:
        response = client.audio.transcriptions.create(file=file, **payload)
    if observations is not None:
        observations.update(provider_observations(response, gemini=False))
    return getattr(response, "text", None), [
        d.get("code") if isinstance(d, dict) else getattr(d, "code", None)
        for d in getattr(response, "languages", None) or ()
    ]


def refusal_reason(exc: Exception) -> str | None:
    """https://developers.openai.com/api/docs/guides/error-codes"""
    from openai import APIStatusError
    if not isinstance(exc, APIStatusError):
        return None
    if exc.status_code == 429:
        if exc.code == "credit_balance_exhausted":
            return "credits_exhausted"
        billing = exc.type == "insufficient_quota" or (exc.code or "").endswith(("spend_limit_exceeded", "usage_limit_exceeded"))
        return "spend_limit" if billing else "rate_limited"
    return "access_denied" if exc.status_code in (401, 402, 403) else None


def confirmed_split_reason(exc: Exception, duration: float) -> str | None:
    from openai import APIStatusError
    return "http_413" if isinstance(exc, APIStatusError) and exc.status_code == 413 else None
