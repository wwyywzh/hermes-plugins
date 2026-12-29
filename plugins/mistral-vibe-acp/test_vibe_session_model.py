import sys
from pathlib import Path
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

from vibe_session_model import session_model_setter, unified_session_model_setter


class SessionModelTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.config = NS(current=NS(active_model=NS(alias="default"), models=[NS(alias="next"), NS(alias="default")]))
        self.config.write = AsyncMock(side_effect=self.write)
        self.agent = NS(_get_session=lambda _: NS(app_server=NS(resources=NS(config=self.config))),
                        _config_options=lambda _: [self.config.current.active_model.alias])
        self.original = AsyncMock(return_value="stock")
        self.setter = session_model_setter(self.original, dict, Mock(side_effect=dict), ValueError, "overrides")

    async def write(self, ops, **kwargs):
        self.assertEqual(ops, [dict(op="set", path="/active_model", value="next", target_layer="overrides")])
        self.assertTrue(kwargs["reload_runtime"])
        self.config.current.active_model.alias = "next"
        return NS(rejected=False, failures=[])

    async def test_selects_model_in_override_layer(self):
        response = await self.setter(self.agent, "model", "session", "next")
        self.assertEqual(response["config_options"], ["next"])
        self.config.write.assert_awaited_once()
        self.original.assert_not_awaited()

    async def test_non_model_requests_use_stock_path(self):
        self.assertEqual(await self.setter(self.agent, "mode", "session", "ask"), "stock")
        self.config.write.assert_not_awaited()

    async def test_unknown_model_is_rejected_without_write(self):
        with self.assertRaisesRegex(ValueError, "Unsupported model"):
            await self.setter(self.agent, "model", "session", "missing")
        self.config.write.assert_not_awaited()

    async def test_current_model_needs_no_write(self):
        await self.setter(self.agent, "model", "session", "default")
        self.config.write.assert_not_awaited()

    async def test_unconfirmed_model_is_rejected(self):
        self.config.write.side_effect = None
        self.config.write.return_value = NS(rejected=False, failures=[])
        with self.assertRaisesRegex(ValueError, "Could not select"):
            await self.setter(self.agent, "model", "session", "next")


class UnifiedSessionModelTest(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls._injected = []
        try:
            import vibe.app_server._model  # noqa: F401
            import vibe.app_server._runtime_resources  # noqa: F401
            import vibe.app_server.protocol  # noqa: F401
        except (ImportError, SyntaxError, OSError):
            import types

            class _ModelConfigWriteParams:
                def __init__(self, **kw):
                    for k, v in kw.items():
                        setattr(self, k, v)

            class _ProtocolError:
                def __init__(self, code, message):
                    self.code = code
                    self.message = message

            class _AppServerResponseError(Exception):
                def __init__(self, error):
                    super().__init__(error.message)
                    self.error = error

            vibe_pkg = sys.modules.get("vibe") or types.ModuleType("vibe")
            app_srv = sys.modules.get("vibe.app_server") or types.ModuleType("vibe.app_server")
            model_mod = types.ModuleType("vibe.app_server._model")
            model_mod.validate_wire = lambda _cls, payload: payload
            rr_mod = types.ModuleType("vibe.app_server._runtime_resources")
            rr_mod._raise_for_write = lambda _resp: None
            proto_mod = types.ModuleType("vibe.app_server.protocol")
            proto_mod.ProtocolError = _ProtocolError
            proto_mod.AppServerResponseError = _AppServerResponseError
            proto_mod.ConfigWriteResponse = object
            proto_mod.ModelConfigWriteParams = _ModelConfigWriteParams

            for mod_name, mod_obj in (
                ("vibe", vibe_pkg),
                ("vibe.app_server", app_srv),
                ("vibe.app_server._model", model_mod),
                ("vibe.app_server._runtime_resources", rr_mod),
                ("vibe.app_server.protocol", proto_mod),
            ):
                if mod_name not in sys.modules:
                    sys.modules[mod_name] = mod_obj
                    cls._injected.append(mod_name)

    @classmethod
    def tearDownClass(cls):
        for name in reversed(cls._injected):
            sys.modules.pop(name, None)

    def setUp(self):
        self.runtime = NS(active_model=NS(alias="deepseek-v4-1-flash-1017"))
        self.applied = []
        self.client = NS(request=AsyncMock())
        self.config_res = NS(
            current=self.runtime,
            _connection=NS(connect=AsyncMock(return_value=self.client)),
            _apply_runtime=lambda rt: self.applied.append(rt) or setattr(self.config_res, "current", rt),
        )
        self.session = NS(id="sess-1", app_server=NS(resources=NS(config=self.config_res)))
        self.agent = NS(
            _get_session=lambda _: self.session,
            _config_options=lambda _: [self.config_res.current.active_model.alias],
        )
        self.original = AsyncMock(return_value="stock")
        self.setter = unified_session_model_setter(self.original, Mock(side_effect=dict), ValueError)

    async def test_selects_model_with_session_only_true(self):
        self.client.request.return_value = {
            "applied": True,
            "runtime": {"active_model": {"alias": "mistral-large-4-0"}},
            "rejected": [],
            "failures": [],
        }
        import vibe.app_server._model as vm
        orig_validate = vm.validate_wire
        vm.validate_wire = lambda _cls, payload: NS(
            applied=payload["applied"],
            runtime=NS(active_model=NS(alias=payload["runtime"]["active_model"]["alias"])),
            rejected=payload["rejected"],
            failures=payload["failures"],
        )
        try:
            resp = await self.setter(self.agent, "model", "sess-1", "mistral-large-4-0")
        finally:
            vm.validate_wire = orig_validate

        self.assertEqual(resp["config_options"], ["mistral-large-4-0"])
        self.client.request.assert_awaited_once()
        method, params = self.client.request.call_args.args
        self.assertEqual(method, "config/model/write")
        self.assertTrue(params.session_only)
        self.assertEqual(params.model_alias, "mistral-large-4-0")
        self.assertEqual(params.session_id, "sess-1")
        self.assertEqual(len(self.applied), 1)

    async def test_rejects_blank_model_and_translates_app_server_error(self):
        from vibe.app_server.protocol import AppServerResponseError, ProtocolError

        with self.assertRaisesRegex(ValueError, "Unsupported model"):
            await self.setter(self.agent, "model", "sess-1", "   ")

        self.client.request.side_effect = AppServerResponseError(
            ProtocolError(code="invalid_params", message="Unknown model 'missing'")
        )
        with self.assertRaisesRegex(ValueError, "Unknown model"):
            await self.setter(self.agent, "model", "sess-1", "missing")
