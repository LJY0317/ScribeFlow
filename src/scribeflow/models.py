"""The supported speech models, their capabilities and reviewed request limits."""

from __future__ import annotations

import os
from dataclasses import dataclass

OPENAI_MODEL = "gpt-transcribe"
GEMINI_MODEL = "gemini-3.5-transcribe"
DETAIL_CHOICES = ("plain", "speakers", "words", "speakers_and_words")


@dataclass(frozen=True)
class RequestLimits:
    max_bytes: int
    target_bytes: int
    max_seconds: int | None = None
    headroom: float = 0.85
    margin_seconds: int = 0


@dataclass(frozen=True)
class ModelSpec:
    provider: str
    context_prompt: bool
    plain: RequestLimits
    advanced: RequestLimits | None = None
    separate_output: bool = False
    upgrades_from: tuple[str, ...] = ()
    details: tuple[str, ...] = ("plain",)
    keywords: bool = True
    language_hint: bool = True

    def limits(self, detail: str) -> RequestLimits:
        if detail not in self.details:
            raise ValueError(f"Model does not support detail={detail}")
        return self.plain if detail == "plain" else self.advanced


# Only reviewed models may be submitted; unknown historical model IDs still
# remain readable in the transcript footer. Limits are application settings,
# not a guarantee of provider availability or accuracy.
MODELS = {
    OPENAI_MODEL: ModelSpec(
        "OpenAI", True, RequestLimits(25_000_000, 24_000_000),
        upgrades_from=("whisper-1", "gpt-4o-transcribe", "gpt-4o-mini-transcribe",
                       "gpt-4o-mini-transcribe-2025-12-15", "gpt-4o-mini-transcribe-2025-03-20"),
    ),
    GEMINI_MODEL: ModelSpec(
        "Google", False, RequestLimits(38_000_000, 37_000_000, 1500, 0.98),
        advanced=RequestLimits(25_000_000, 24_000_000, 125, margin_seconds=5),
        separate_output=True, details=DETAIL_CHOICES,
    ),
}


# Reasons a provider may give for rejecting a request before processing it.
REFUSAL_REASONS = {
    "credits_exhausted": "its prepaid credits are used up",
    "spend_limit": "a spending or usage limit was reached",
    "rate_limited": "its usage limit is refusing requests at the moment",
    "access_denied": "its key, permission or billing was rejected",
}


class ProviderRefused(RuntimeError):
    """The provider rejected a request without processing it; the audio was not charged."""

    def __init__(self, provider: str, reason: str):
        super().__init__(f"{provider}: {REFUSAL_REASONS[reason]}")
        self.provider, self.reason = provider, reason


class ProvidersUnavailable(RuntimeError):
    """Every provider able to do this transcription refused it."""

    code = "providers_unavailable"

    def __init__(self, refusals: list[ProviderRefused]):
        super().__init__("; ".join(map(str, refusals)))
        self.refusals = refusal_records(refusals)


def refusal_records(refusals: list[ProviderRefused]) -> list[dict]:
    return [{"provider": item.provider, "reason": item.reason} for item in refusals]


def configured_model() -> str:
    model = os.environ.get("SCRIBEFLOW_TRANSCRIPTION_MODEL", "").strip() or next(iter(MODELS), "")
    if model not in MODELS:
        raise ValueError("The configured default is not a registered transcription model")
    return model


def model_spec(model: str = "") -> ModelSpec:
    if not isinstance(model, str):
        raise ValueError("Model ID must be text")
    selected = model or configured_model()
    if selected not in MODELS:
        raise ValueError("Select a registered transcription model: " + ", ".join(MODELS))
    return MODELS[selected]


def model_limits(model: str = "", detail: str = "plain") -> RequestLimits:
    return model_spec(model).limits(detail)


def capabilities(default_model: str) -> dict:
    model_spec(default_model)
    return {
        "default_model": default_model,
        "models": [
            {"model": model, "provider": spec.provider, "keywords": spec.keywords, "language_hint": spec.language_hint,
             "context_prompt": spec.context_prompt, "details": list(spec.details),
             "limits": {d: {"max_bytes": spec.limits(d).max_bytes, "max_seconds": spec.limits(d).max_seconds}
                        for d in spec.details},
             "separate_output": spec.separate_output, "upgrades_from": list(spec.upgrades_from),
             "detail_note": ("Experimental; speaker labels and word times are segment-local. "
                             "Use only when the task benefits; word timing may reduce accuracy.")
                            if spec.advanced else None}
            for model, spec in MODELS.items()
        ],
        "output_formats": ["txt", "md"],
        "default_output_format": "txt",
        "reuse_only_default": False,
        "availability_basis": "registered_configuration_not_provider_health_check",
    }
