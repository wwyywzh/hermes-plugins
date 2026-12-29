"""Compatibility-layer tests: version upgrades must not disable the plugin."""
import sys
import types
import unittest
from contextlib import contextmanager
from unittest.mock import patch

import vibe_compat

_ROOTS = ("vibe", "acp", "mistralai", "mistralai_vibe_local_harness")
_MISSING = object()


def _materialise(spec, module, attr):
    head, _, rest = attr.partition(".")
    holder = spec.setdefault(module, {})
    if not rest:
        holder.setdefault(head, object())
        return
    holder_cls = holder.get(head)
    if not isinstance(holder_cls, type):
        holder_cls = type(head, (), {})
        holder[head] = holder_cls
    if not hasattr(holder_cls, rest):
        setattr(holder_cls, rest, lambda *args, **kwargs: None)


def _build(present, absent=()):
    spec = {}
    for module, attrs, _optional in present:
        spec.setdefault(module, {})
        for attr in attrs:
            if f"{module}.{attr}" in absent or module in absent:
                continue
            _materialise(spec, module, attr)
    return spec


def _to_modules(spec):
    mods = {}
    for name, attrs in spec.items():
        parts = name.split(".")
        for index in range(1, len(parts) + 1):
            modname = ".".join(parts[:index])
            module = mods.setdefault(modname, types.ModuleType(modname))
            module.__path__ = []
        for key, value in attrs.items():
            setattr(mods[name], key, value)
    for name, module in mods.items():
        parts = name.split(".")
        if len(parts) > 1:
            setattr(mods[".".join(parts[:-1])], parts[-1], module)
    return mods


@contextmanager
def sandbox(present, absent=()):
    """Isolate Vibe-related imports: only ``present`` seams exist in here.

    Popping ``sys.modules`` is not enough when the real package is installed —
    ``importlib`` would simply re-import it from disk — so a meta-path blocker
    rejects any root we did not fake.
    """
    saved = {name: mod for name, mod in sys.modules.items()
             if name.split(".")[0] in _ROOTS}
    for name in saved:
        sys.modules.pop(name, None)

    class _BlockRealImports:
        def find_spec(self, fullname, path=None, target=None):
            if fullname.split(".")[0] in _ROOTS:
                raise ImportError(f"test sandbox blocks {fullname}")
            return None

    blocker = _BlockRealImports()
    sys.meta_path.insert(0, blocker)
    try:
        sys.modules.update(_to_modules(_build(present, absent)))
        vibe_compat.reset_cache()
        yield
    finally:
        if blocker in sys.meta_path:
            sys.meta_path.remove(blocker)
        for name in [n for n in sys.modules if n.split(".")[0] in _ROOTS]:
            sys.modules.pop(name, None)
        sys.modules.update(saved)
        vibe_compat.reset_cache()


class VersionTest(unittest.TestCase):
    def test_major_parsing_tolerates_prereleases(self):
        self.assertEqual(vibe_compat.version_major("3.1.5"), 3)
        self.assertEqual(vibe_compat.version_major("3.2.0rc1"), 3)
        self.assertEqual(vibe_compat.version_major("10.0.0.post1"), 10)
        self.assertIsNone(vibe_compat.version_major(None))
        self.assertIsNone(vibe_compat.version_major("unknown"))

    def test_installed_version_is_a_string_or_none(self):
        value = vibe_compat.installed_version()
        self.assertTrue(value is None or isinstance(value, str))


class DetectTest(unittest.TestCase):
    def test_runs_on_an_untested_version_when_seams_are_present(self):
        with sandbox(vibe_compat.UNIFIED_SEAMS):
            report = vibe_compat.detect("9.9.9")
        self.assertTrue(report.usable)
        self.assertEqual(report.generation, "unified")
        self.assertEqual(report.missing, ())
        self.assertTrue(any("9.9.9" in note for note in report.notes))

    def test_tested_version_carries_no_note(self):
        with sandbox(vibe_compat.UNIFIED_SEAMS):
            report = vibe_compat.detect("3.1.5")
        self.assertTrue(report.usable)
        self.assertEqual(report.notes, ())

    def test_missing_seam_names_the_symbol_and_blocks(self):
        broken = "mistralai_vibe_local_harness.vibe.adapters.mistral.execute_mistral_completion"
        with sandbox(vibe_compat.UNIFIED_SEAMS, absent=(broken,)):
            report = vibe_compat.detect("3.2.0")
        self.assertFalse(report.usable)
        self.assertIn(broken, report.missing)
        message = report.failure_message()
        self.assertIn(broken, message)
        self.assertIn("3.2.0", message)

    def test_optional_seams_never_block(self):
        optional_only = tuple(seam for seam in vibe_compat.UNIFIED_SEAMS if seam[2])
        self.assertTrue(optional_only)
        with sandbox(vibe_compat.UNIFIED_SEAMS, absent=tuple(
                f"{seam[0]}.{attr}" for seam in optional_only for attr in seam[1])):
            report = vibe_compat.detect("3.1.5")
        self.assertTrue(report.usable)
        self.assertEqual(report.missing, ())

    def test_two_x_selects_legacy_generation(self):
        with sandbox(vibe_compat.LEGACY_SEAMS):
            report = vibe_compat.detect("2.24.5")
        self.assertTrue(report.usable)
        self.assertEqual(report.generation, "legacy")

    def test_nothing_installed_reports_both_generations(self):
        with sandbox(()):
            report = vibe_compat.detect("3.1.5")
        self.assertFalse(report.usable)
        self.assertTrue(report.missing)
        self.assertIn("mistral-vibe-acp", report.failure_message())

    def test_cached_report_is_reused_until_reset(self):
        with sandbox(vibe_compat.UNIFIED_SEAMS):
            first = vibe_compat.cached_report()
            self.assertIs(first, vibe_compat.cached_report())
            vibe_compat.reset_cache()
            self.assertIsNot(first, vibe_compat.cached_report())


class TolerantHelperTest(unittest.TestCase):
    def test_clamp_level_picks_nearest_supported(self):
        levels = ("low", "high", "max")
        self.assertEqual(vibe_compat.clamp_level("low", levels), "low")
        self.assertEqual(vibe_compat.clamp_level("none", levels), "low")
        self.assertEqual(vibe_compat.clamp_level("medium", levels), "low")
        self.assertEqual(vibe_compat.clamp_level("ultra", levels), "max")
        self.assertEqual(vibe_compat.clamp_level("high", ()), "high")

    def test_write_params_falls_back_to_a_plain_payload(self):
        with sandbox(()):
            params = vibe_compat.model_write_params("sess", "mistral-medium-latest")
        self.assertEqual(params, {"session_id": "sess", "model_alias": "mistral-medium-latest",
                                  "session_only": True})

    def test_write_params_uses_the_vibe_type_when_present(self):
        class Params:
            def __init__(self, **kwargs):
                self.__dict__.update(kwargs)

        seams = (("vibe.app_server.protocol", ("ModelConfigWriteParams",), False),)
        with sandbox(seams):
            with patch.dict(sys.modules["vibe.app_server.protocol"].__dict__,
                            {"ModelConfigWriteParams": Params}):
                params = vibe_compat.model_write_params("sess", "glm")
        self.assertIsInstance(params, Params)
        self.assertTrue(params.session_only)

    def test_coerce_write_response_falls_back_to_raw_fields(self):
        with sandbox(()):
            reply = vibe_compat.coerce_write_response(
                {"applied": True, "runtime": "RUNTIME", "rejected": [], "failures": []})
            self.assertTrue(reply.applied)
            self.assertEqual(reply.runtime, "RUNTIME")
            self.assertEqual(reply.rejected, ())
        with sandbox(()):
            reply = vibe_compat.coerce_write_response(
                {"applied": False, "rejected": ["bad alias"], "failures": []})
            self.assertFalse(reply.applied)
            self.assertEqual(reply.rejected, ["bad alias"])

    def test_coerce_write_response_reports_a_rejected_reply_shape(self):
        seams = (("vibe.app_server._model", ("validate_wire",), True),
                 ("vibe.app_server.protocol", ("ConfigWriteResponse",), True))
        with sandbox(seams):
            module = sys.modules["vibe.app_server._model"]

            def exploding(_cls, _raw):
                raise ValueError("field 'runtime' is not a Runtime object")

            module.validate_wire = exploding
            with self.assertRaises(vibe_compat.IntegrationError) as ctx:
                vibe_compat.coerce_write_response({"applied": True})
        message = str(ctx.exception)
        self.assertIn("config/model/write", message)
        self.assertIn("mistral-vibe-acp", message)

    def test_raise_for_write_reads_a_plain_mapping(self):
        with sandbox(()):
            vibe_compat.raise_for_write({"rejected": [], "failures": []})
            with self.assertRaises(ValueError):
                vibe_compat.raise_for_write({"rejected": [], "failures": ["bad alias"]})

    def test_unified_seams_require_acp_request_error(self):
        broken = "acp.RequestError"
        with sandbox(vibe_compat.UNIFIED_SEAMS, absent=(broken,)):
            report = vibe_compat.detect("3.2.0")
        self.assertFalse(report.usable)
        self.assertIn(broken, report.missing)

    def test_raise_for_write_uses_the_reply_fields_without_the_helper(self):
        with sandbox(()):
            vibe_compat.raise_for_write(types.SimpleNamespace(rejected=[], failures=[]))
            with self.assertRaises(ValueError):
                vibe_compat.raise_for_write(
                    types.SimpleNamespace(rejected=[], failures=["bad alias"]))

    def test_app_server_error_message_reads_error_message(self):
        exc = Exception("boom")
        exc.error = types.SimpleNamespace(message="Unknown model 'missing'")
        self.assertEqual(vibe_compat.app_server_error_message(exc), "Unknown model 'missing'")
        self.assertIsNone(vibe_compat.app_server_error_message(Exception("plain")))

    def test_credential_rejection_adapts_to_the_helper_arity(self):
        seams = (("mistralai_vibe_local_harness.vibe._completion",
                  ("credential_rejection",), False),)
        with sandbox(seams):
            module = sys.modules["mistralai_vibe_local_harness.vibe._completion"]
            module.credential_rejection = lambda failure, sent=None: ("two", failure, sent)
            self.assertEqual(vibe_compat.credential_rejection("f", "s"), ("two", "f", "s"))
            module.credential_rejection = lambda failure: ("one", failure)
            self.assertEqual(vibe_compat.credential_rejection("f", "s"), ("one", "f"))


class ReasoningFallbackTest(unittest.TestCase):
    def _route(self, levels, can_turn_off):
        from dataclasses import dataclass

        @dataclass(frozen=True)
        class Route:
            model: str = "x"
            temperature: float = 1.0
            thinking: str = "high"
            top_p: float | None = None
            reasoning: object = None
            request_thinking: str | None = None

        return Route(reasoning=types.SimpleNamespace(levels=levels, can_turn_off=can_turn_off))

    def test_clamps_without_the_harness_helpers(self):
        from vibe_native_completion import _apply_reasoning_to_route

        always_on = self._route(("low", "high", "max"), False)
        can_off = self._route(("none", "low", "high", "max"), True)
        with sandbox(()):
            self.assertEqual(_apply_reasoning_to_route(always_on, "none").thinking, "low")
            self.assertEqual(_apply_reasoning_to_route(always_on, "xhigh").thinking, "max")
            self.assertEqual(_apply_reasoning_to_route(can_off, "none").thinking, "off")
            self.assertEqual(_apply_reasoning_to_route(can_off, "medium").thinking, "low")
            self.assertIsNone(_apply_reasoning_to_route(always_on, None).request_thinking)


class InstallDispatchTest(unittest.TestCase):
    def test_generation_drives_which_installer_runs(self):
        import vibe_native_completion as vnc

        calls = []
        with patch.object(vnc, "_install_unified", lambda agent: calls.append(("unified", agent))), \
                patch.object(vnc, "_install_legacy", lambda agent, cls: calls.append(("legacy", agent))):
            vnc.install("AGENT", generation="unified")
        self.assertEqual(calls, [("unified", "AGENT")])

    def test_broken_integration_falls_back_to_seam_probe(self):
        import vibe_native_completion as vnc

        calls = []
        with sandbox(vibe_compat.UNIFIED_SEAMS):
            vibe_compat.reset_cache()
            with patch.object(vnc, "_install_unified", lambda agent: calls.append(agent)):
                vnc.install("AGENT")
        self.assertEqual(calls, ["AGENT"])


if __name__ == "__main__":
    unittest.main()
