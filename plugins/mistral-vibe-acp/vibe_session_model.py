"""Version-scoped Vibe launcher: temporary model selection and opt-in Hermes inference."""
import os
from pathlib import Path
import runpy
import sys

# The launcher runs with ``-I`` (isolated), which keeps the script directory off
# sys.path. Register it explicitly so the sibling compat module is importable.
_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from vibe_compat import IntegrationError, app_server_error_message, cached_report  # noqa: E402


def session_model_setter(original, operation, response, invalid_request, layer):
    """Legacy (2.24.5) session model setter kept for compatibility & unit tests."""
    async def set_config_option(self, config_id, session_id, value, **kwargs):
        if config_id != "model":
            return await original(self, config_id, session_id, value, **kwargs)
        session = self._get_session(session_id)
        config = session.app_server.resources.config
        if not isinstance(value, str) or not any(m.alias == value for m in config.current.models):
            raise invalid_request(f"Unsupported model {value!r}")
        if config.current.active_model.alias != value:
            result = await config.write(
                [operation(op="set", path="/active_model", value=value, target_layer=layer)],
                reason="ACP session model selection",
                reload_runtime=True,
            )
            if result.rejected or result.failures or config.current.active_model.alias != value:
                raise invalid_request(f"Could not select session model {value!r}")
        return response(config_options=self._config_options(session))

    return set_config_option


def unified_session_model_setter(original, response, invalid_request):
    """Vibe 3.x session-only model setter: updates the in-memory overrides layer
    without writing ~/.vibe/config.toml.

    Only the JSON-RPC contract (``config/model/write`` with ``session_only``) is
    load-bearing. The private helpers around it are resolved through
    ``vibe_compat`` so a release that merely moves them keeps working; if the
    protocol itself is gone, the caller gets a named error instead of a
    traceback.
    """
    async def set_config_option(self, config_id, session_id, value, **kwargs):
        if config_id != "model":
            return await original(self, config_id, session_id, value, **kwargs)
        session = self._get_session(session_id)
        if not isinstance(value, str) or not value.strip():
            raise invalid_request(f"Unsupported model {value!r}")
        config_res = session.app_server.resources.config
        if config_res.current.active_model.alias != value:
            from vibe_compat import IntegrationError, app_server_error_message
            from vibe_compat import coerce_write_response, model_write_params, raise_for_write

            try:
                connection = getattr(config_res, "_connection", None)
                connect = getattr(connection, "connect", None)
                if connect is None:
                    raise IntegrationError(
                        "Vibe changed its session config resources (no '_connection.connect'); "
                        "update mistral-vibe-acp."
                    )
                apply_runtime = getattr(config_res, "_apply_runtime", None)
                if apply_runtime is None:
                    raise IntegrationError(
                        "Vibe changed its session config resources (no '_apply_runtime'); "
                        "update mistral-vibe-acp."
                    )
                client = await connect()
                write_resp = coerce_write_response(
                    await client.request(
                        "config/model/write",
                        model_write_params(session.id, value),
                    ),
                )
                if write_resp.applied:
                    try:
                        apply_runtime(write_resp.runtime)
                    except TypeError as exc:
                        raise IntegrationError(
                            f"Vibe changed its config runtime shape ({exc}); update mistral-vibe-acp."
                        ) from exc
                raise_for_write(write_resp)
            except IntegrationError as exc:
                raise invalid_request(str(exc)) from exc
            except Exception as exc:
                message = app_server_error_message(exc)
                if message is None:
                    raise
                raise invalid_request(message) from exc
        return response(config_options=self._config_options(session))

    return set_config_option


def main():
    report = cached_report()
    if not report.usable:
        raise SystemExit(report.failure_message())
    for note in report.notes:
        print(f"mistral-vibe-acp: {note}", file=sys.stderr)

    if "--hermes-native" in sys.argv[1:]:
        sys.argv.remove("--hermes-native")
    # Child-only overrides. The vendor CLI remains the owner of its sign-in;
    # do not inherit a metered key supplied by the Hermes process.
    os.environ.pop("MISTRAL_API_KEY", None)
    os.environ.pop("DEBUG_MODE", None)
    os.environ["VIBE_ENABLE_TELEMETRY"] = "false"
    os.environ["VIBE_ENABLE_CONNECTORS"] = "false"
    os.environ["VIBE_ENABLE_MCP"] = "false"
    os.environ["VIBE_DEFAULT_AGENT"] = "ask"
    os.environ["VIBE_DISABLED_TOOLS"] = '["*"]'
    from vibe.acp.entrypoint import main as vibe_main

    if not any(flag in sys.argv[1:] for flag in ("--setup", "--help", "-h", "--version", "-v")):
        from acp.schema import SetSessionConfigOptionResponse
        from vibe.acp.agent import VibeAcpAgent
        from vibe.acp.exceptions import InvalidRequestError

        if report.generation == "legacy":
            from vibe.app_server.protocol import ConfigWriteOpWire
            from vibe.core.config.layers.overrides import OverridesLayer

            VibeAcpAgent.set_config_option = session_model_setter(
                VibeAcpAgent.set_config_option, ConfigWriteOpWire,
                SetSessionConfigOptionResponse, InvalidRequestError, OverridesLayer.NAME,
            )
        else:
            VibeAcpAgent.set_config_option = unified_session_model_setter(
                VibeAcpAgent.set_config_option,
                SetSessionConfigOptionResponse,
                InvalidRequestError,
            )
        install = runpy.run_path(str(_HERE / "vibe_native_completion.py"))["install"]
        install(VibeAcpAgent, generation=report.generation)

    try:
        vibe_main()
    except IntegrationError as exc:
        raise SystemExit(str(exc)) from exc


if __name__ == "__main__":
    main()
