"""OpenAI prerecorded speech adapter; no Drive credentials."""

from pathlib import Path

from .credentials import get_api_key
from .provenance import provider_observations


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


def confirmed_split_reason(exc: Exception, duration: float) -> str | None:
    from openai import APIStatusError
    return "http_413" if isinstance(exc, APIStatusError) and exc.status_code == 413 else None
