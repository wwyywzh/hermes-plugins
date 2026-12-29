"""Capability-based compatibility with ``mistral-vibe`` releases.

The plugin reaches into Vibe through a fixed set of module/attribute seams. Vibe
ships new versions often, and an exact-version gate turns every upgrade into a
hard failure even when nothing the plugin uses has changed. This module answers
a narrower question than "which version is this?":

    Are the seams this plugin integrates against still present?

* Every required seam present -> the plugin runs, whatever the version string
  says. A version outside ``TESTED_VERSIONS`` is reported as an informational
  note, never as a refusal.
* A required seam missing -> the plugin stops *before* serving a request and
  names the exact symbol that moved, so the fix is obvious.

Optional seams (private app-server write helpers, reasoning helpers) are probed
too, but their absence degrades to a local fallback instead of disabling the
plugin.
"""
from __future__ import annotations

import importlib
import inspect
import logging
import re
import sys
from dataclasses import dataclass

log = logging.getLogger(__name__)

# Versions this plugin's seams have been exercised against. Not a whitelist:
# anything else that still exposes the seams below is accepted with a note.
TESTED_VERSIONS = ("2.24.5", "3.1.5", "3.2.0", "3.2.1")
RECOMMENDED_INSTALL = "uv tool install mistral-vibe"

# (module, dotted attributes, optional)
Seam = tuple[str, tuple[str, ...], bool]

_UNIFIED_HARNESS_MODULES = (
    ("mistralai_vibe_local_harness.protocol", (
        "RustAssistantMessage", "RustSystemMessage", "RustUserMessage", "RustToolMessage",
        "RustTextContentBlock", "RustReasoningPart", "RustReasoningTextContent",
        "RustModelToolCallPart", "RustJsonToolArguments", "RustInvalidJsonToolArguments",
        "RustToolDefinition", "RustCompletionResultToolCallPart",
    ), False),
    ("mistralai_vibe_local_harness.vibe._completion", ("credential_rejection",), False),
    ("mistralai_vibe_local_harness.vibe._credential_wait", ("resolve_credential",), False),
    ("mistralai_vibe_local_harness.vibe._credentials", ("ProviderAuthRequired",), False),
    ("mistralai_vibe_local_harness.vibe.adapters._provider_failure", ("read_provider_failure",), False),
    ("mistralai_vibe_local_harness.vibe.adapters.mistral", ("execute_mistral_completion",), False),
    ("mistralai_vibe_local_harness.vibe.completion_profile", (
        "WireFormat", "fit_reasoning", "request_reasoning",
    ), True),
)

UNIFIED_SEAMS: tuple[Seam, ...] = (
    ("acp", ("RequestError",), False),
    ("acp.schema", (
        "SetSessionConfigOptionResponse", "AgentMessageChunk", "AgentThoughtChunk",
        "TextContentBlock",
    ), False),
    ("vibe.acp.entrypoint", ("main",), False),
    ("vibe.acp.agent", (
        "VibeAcpAgent", "VibeAcpAgent.set_config_option", "VibeAcpAgent.ext_method",
        "VibeAcpAgent.prompt",
    ), False),
    ("vibe.acp.exceptions", ("InvalidRequestError",), False),
    ("vibe.core.config", ("DEFAULT_MISTRAL_API_ENV_KEY",), False),
    ("vibe.core.tools.mcp.registry", ("MCPRegistry", "MCPRegistry.get_tools_async"), False),
    ("mistralai.client.chat", ("Chat", "Chat.stream_async", "Chat.complete_async"), False),
    ("vibe.app_server._model", ("validate_wire",), True),
    ("vibe.app_server._runtime_resources", ("_raise_for_write",), True),
    ("vibe.app_server.protocol", ("ConfigWriteResponse", "ModelConfigWriteParams"), True),
) + _UNIFIED_HARNESS_MODULES

LEGACY_SEAMS: tuple[Seam, ...] = (
    ("acp", ("RequestError",), False),
    ("acp.schema", ("AgentMessageChunk", "AgentThoughtChunk", "TextContentBlock"), False),
    ("vibe.acp.entrypoint", ("main",), False),
    ("vibe.acp.agent", ("VibeAcpAgent", "VibeAcpAgent.set_config_option"), False),
    ("vibe.acp.exceptions", ("InvalidRequestError",), False),
    ("vibe.app_server._legacy_session_runtime", ("LegacySessionRuntimeController",), False),
    ("vibe.core.config", ("DEFAULT_MISTRAL_API_ENV_KEY",), False),
    ("vibe.core.config.layers.overrides", ("OverridesLayer",), True),
    ("vibe.core.tools.mcp.registry", ("MCPRegistry",), False),
    ("vibe.core.types", ("AvailableTool", "LLMMessage"), False),
)


class IntegrationError(RuntimeError):
    """A Vibe seam this plugin depends on no longer exists."""


@dataclass(frozen=True)
class CompatReport:
    version: str | None
    generation: str | None  # "unified" | "legacy" | None
    missing: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()

    @property
    def usable(self) -> bool:
        return self.generation is not None

    def failure_message(self) -> str:
        version = self.version or "an unknown version"
        rows = "\n".join(f"  - {item}" for item in self.missing) or "  - (no detail available)"
        return (
            f"Mistral Vibe ({version}) does not expose the integration seams "
            f"mistral-vibe-acp needs:\n{rows}\n"
            f"This plugin is tested against Vibe {', '.join(TESTED_VERSIONS)}. "
            f"Install that build ({RECOMMENDED_INSTALL}) or update mistral-vibe-acp "
            f"for the installed release."
        )


def installed_version() -> str | None:
    try:
        from importlib.metadata import version
        return version("mistral-vibe")
    except Exception:
        return None


def version_major(raw: str | None) -> int | None:
    if not raw:
        return None
    match = re.match(r"\s*(\d+)", str(raw))
    return int(match.group(1)) if match else None


def _resolve(module, dotted: str) -> bool:
    obj = module
    for part in dotted.split("."):
        try:
            obj = getattr(obj, part)
        except AttributeError:
            return False
    return True


def missing_seams(seams: tuple[Seam, ...], *, include_optional: bool = False) -> tuple[str, ...]:
    """``("module.attr", ...)`` for every required seam that is not resolvable."""
    missing: list[str] = []
    for module_name, attrs, optional in seams:
        if optional and not include_optional:
            continue
        try:
            module = importlib.import_module(module_name)
        except Exception as exc:  # ImportError, SyntaxError, OSError, ...
            missing.append(f"{module_name} ({type(exc).__name__})")
            continue
        for attr in attrs:
            if not _resolve(module, attr):
                missing.append(f"{module_name}.{attr}")
    return tuple(missing)


def detect(version: str | None = None) -> CompatReport:
    """Decide which integration generation is usable; never raises."""
    installed = version if version is not None else installed_version()
    notes: list[str] = []
    if installed and installed not in TESTED_VERSIONS and version_major(installed) is not None:
        notes.append(
            f"Vibe {installed} is not one of the tested builds "
            f"({', '.join(TESTED_VERSIONS)}); continuing because every integration seam is present."
        )

    unified_missing = missing_seams(UNIFIED_SEAMS)
    legacy_missing = missing_seams(LEGACY_SEAMS)
    major = version_major(installed)

    # Vibe 2.x shipped the legacy session runtime; 3.x and later the unified one.
    # Both present (unlikely) -> follow the version, else prefer unified, which
    # is the modern contract.
    prefer_legacy = major is not None and major < 3
    if prefer_legacy and not legacy_missing:
        return CompatReport(installed, "legacy", (), tuple(notes))
    if not unified_missing:
        return CompatReport(installed, "unified", (), tuple(notes))
    if not legacy_missing:
        return CompatReport(installed, "legacy", (), tuple(notes))
    return CompatReport(installed, None, unified_missing, tuple(notes))


_CACHED: CompatReport | None = None


def cached_report() -> CompatReport:
    global _CACHED
    if _CACHED is None:
        _CACHED = detect()
    return _CACHED


def reset_cache() -> None:
    global _CACHED
    _CACHED = None


# --- tolerant accessors for optional private helpers -------------------------
# These let the plugin keep working when a release merely moves/renames a
# helper, while still failing loudly if the actual protocol is gone.


def _reply_field(resp, name, default=None):
    """Field of an app-server reply, whether it is a model or a plain mapping."""
    if isinstance(resp, dict):
        return resp.get(name, default)
    return getattr(resp, name, default)


class _RawWriteReply:
    """Field view over an unvalidated ``config/model/write`` reply.

    Used when the private validator that used to build the typed reply has
    moved: the JSON-RPC contract still answers with ``applied``/``runtime``/
    ``rejected``/``failures``, so the caller keeps working.
    """

    __slots__ = ("_raw",)

    def __init__(self, raw):
        self._raw = raw

    @property
    def applied(self) -> bool:
        return bool(_reply_field(self._raw, "applied", False))

    @property
    def runtime(self):
        return _reply_field(self._raw, "runtime")

    @property
    def rejected(self):
        return _reply_field(self._raw, "rejected") or ()

    @property
    def failures(self):
        return _reply_field(self._raw, "failures") or ()


def coerce_write_response(raw):
    """Validated reply when the typed wire helper exists, else a field view.

    The typed validator is an optional seam: a release that moves it must not
    break model selection. A validator that exists but rejects the reply is a
    real protocol change and is reported by name.
    """
    if isinstance(raw, _RawWriteReply):
        return raw
    try:
        from vibe.app_server._model import validate_wire
        from vibe.app_server.protocol import ConfigWriteResponse
    except Exception as exc:
        log.debug(
            "mistral-vibe-acp: typed config write reply unavailable (%s); "
            "reading the raw reply fields instead.", type(exc).__name__,
        )
        return _RawWriteReply(raw)
    try:
        return validate_wire(ConfigWriteResponse, raw)
    except Exception as exc:
        raise IntegrationError(
            "Vibe rejected the config/model/write reply shape "
            f"({type(exc).__name__}: {exc}); update mistral-vibe-acp."
        ) from exc


def model_write_params(session_id: str, model_alias: str):
    """Params object for ``config/model/write``; a plain dict if the type moved."""
    try:
        from vibe.app_server.protocol import ModelConfigWriteParams
    except Exception:
        return {"session_id": session_id, "model_alias": model_alias, "session_only": True}
    return ModelConfigWriteParams(session_id=session_id, model_alias=model_alias, session_only=True)


def raise_for_write(resp) -> None:
    """Surface a rejected/failed write; falls back to the reply's own fields."""
    try:
        from vibe.app_server._runtime_resources import _raise_for_write
    except Exception:
        _raise_for_write = None
    if _raise_for_write is not None:
        _raise_for_write(resp)
        return
    rejected = _reply_field(resp, "rejected") or ()
    failures = _reply_field(resp, "failures") or ()
    if rejected or failures:
        raise ValueError(f"Vibe rejected the config write: {rejected or failures}")


def app_server_error_message(exc: BaseException) -> str | None:
    """Message of an app-server response error, whatever it is called now."""
    error = getattr(exc, "error", None)
    message = getattr(error, "message", None)
    if isinstance(message, str) and message:
        return message
    if type(exc).__name__.endswith("AppServerResponseError"):
        return str(exc) or None
    return None


def credential_rejection(failure, sent=None):
    """Provider rejection reason from a failure.

    Newer harnesses take ``(failure, sent)``; older ones take ``failure`` alone.
    The arity is read from the callable so both shapes keep working.
    """
    from mistralai_vibe_local_harness.vibe._completion import (
        credential_rejection as impl,
    )
    try:
        arity = len(inspect.signature(impl).parameters)
    except (TypeError, ValueError):
        arity = 1
    return impl(failure, sent) if arity >= 2 else impl(failure)


def reasoning_helpers():
    """``(WireFormat, fit_reasoning, request_reasoning)`` or ``None`` when absent."""
    try:
        from mistralai_vibe_local_harness.vibe.completion_profile import (
            WireFormat,
            fit_reasoning,
            request_reasoning,
        )
    except Exception:
        return None
    return WireFormat, fit_reasoning, request_reasoning


_RANK = {"off": 0, "none": 0, "minimal": 1, "low": 1, "medium": 2, "high": 3, "max": 4,
         "xhigh": 4, "ultra": 4}


def _rank(level: str) -> int:
    return _RANK.get(str(level).strip().lower(), 2)


def clamp_level(level: str, levels) -> str:
    """Largest supported level that does not exceed ``level`` (Vibe's floor rule).

    A model with a narrower ladder keeps the closest *lower* tier, matching
    ``fit_reasoning``; a request below the ladder falls back to its lowest tier.
    """
    levels = tuple(levels or ())
    if not levels:
        return level
    if level in levels:
        return level
    ordered = sorted(levels, key=_rank)
    target = _rank(level)
    chosen = ordered[0]
    for candidate in ordered:
        if _rank(candidate) <= target:
            chosen = candidate
        else:
            break
    return chosen


def describe(seams: tuple[Seam, ...]) -> list[str]:
    """Readable seam list, for diagnostics and tests."""
    rows = []
    for module_name, attrs, optional in seams:
        rows.append(f"{module_name}: {', '.join(attrs)}{' (optional)' if optional else ''}")
    return rows


__all__ = [
    "CompatReport", "IntegrationError", "LEGACY_SEAMS", "TESTED_VERSIONS", "UNIFIED_SEAMS",
    "app_server_error_message", "cached_report", "clamp_level", "coerce_write_response",
    "credential_rejection", "describe", "detect", "installed_version", "missing_seams",
    "model_write_params", "raise_for_write", "reasoning_helpers", "reset_cache",
    "version_major",
]
