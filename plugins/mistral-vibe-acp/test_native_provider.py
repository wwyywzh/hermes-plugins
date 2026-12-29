from contextlib import contextmanager
import json
from contextvars import ContextVar
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
from typing import Any
import unittest

import live_stream
from native_provider import client_class, METHOD, repair_launcher, response_from_wire
from vibe_native_completion import (
    _wire_from_rust_result,
    prepare_messages,
    prepare_rust_messages,
    prepare_rust_tools,
    prepare_tools,
)

MESSAGES = [dict(role="system", content="Hermes system"), dict(role="user", content="Please read it.")]
TOOL: dict[str, Any] = dict(type="function", function=dict(name="read_file", description="Read a file", parameters={}))
RESULT: dict[str, Any] = dict(model="fixture", message=dict(tool_calls=[dict(
    id="tool-call", function=dict(name="read_file", arguments='{"path":"fixture"}'),
)]), usage=dict(prompt_tokens=12, completion_tokens=4, cached_tokens=3))


class PoolScopeTest(unittest.TestCase):
    def setUp(self):
        from agent.secret_scope import reset_multiplex_context, set_multiplex_context
        from hermes_constants import get_routing_process_hermes_home
        from hermes_scope import BoundSecrets, LOCAL_OWNER, LOCAL_TENANT, Scope, push_state
        self.addCleanup(reset_multiplex_context, set_multiplex_context(True))
        self.launch = str(get_routing_process_hermes_home())
        self.foreign = str(Path(self.launch) / 'profiles' / 'foreign')
        self.local = Scope(LOCAL_TENANT, self.launch, LOCAL_OWNER)
        self.hosted = Scope('test-tenant', self.launch, LOCAL_OWNER, owner=LOCAL_OWNER, can_administer=True)
        self.secrets = BoundSecrets({}, None)
        self.foreign_secrets = BoundSecrets({}, self.foreign)
        self.push_state = push_state

    def test_explicit_unstamped_launch_scope_can_reuse_workers(self):
        from hermes_constants import hermes_home_key
        from native_provider import _pool_home
        with self.push_state(scope=self.local, home=self.launch, secrets=self.secrets):
            self.assertEqual(_pool_home(), hermes_home_key(self.launch))

    def test_absent_foreign_conflicting_and_hosted_scopes_cannot_reuse(self):
        from native_provider import _pool_home
        for scope, home, secrets in (
            (None, self.launch, None),
            (None, self.launch, self.secrets),
            (self.local, self.launch, None),
            (self.local, self.foreign, self.secrets),
            (self.local, self.launch, self.foreign_secrets),
            (self.hosted, self.launch, self.secrets),
        ):
            with self.subTest(scope=scope, home=home, secrets=secrets):
                with self.push_state(scope=scope, home=home, secrets=secrets):
                    self.assertIsNone(_pool_home())


class NativeProviderTest(unittest.TestCase):
    def test_structured_request_does_not_run_vibe_tools_or_prompt(self):
        calls = []

        class ACPBase:
            @contextmanager
            def _session(self, seconds, *, allow_file_requests):
                if allow_file_requests:
                    raise AssertionError("Native mode must deny ACP filesystem requests")
                def send(method, params, **options):
                    calls.append((method, params))
                    return RESULT
                yield {"sessionId": "session"}, send

            def _select_requested_model(self, session, request, requested):
                self.selected = requested

        cls = client_class(ACPBase, ContextVar("test", default=None), live_stream)
        c = cls()
        response = c._create_chat_completion(model="fixture", messages=MESSAGES, tools=[TOOL])
        self.assertEqual(c.selected, "fixture")
        method, payload = calls[0]
        self.assertEqual(method, METHOD)
        self.assertEqual(payload["messages"], MESSAGES)
        self.assertEqual(payload["tools"], [TOOL])
        self.assertIsInstance(response, NS)
        assert isinstance(response, NS)
        self.assertEqual(response.choices[0].message.tool_calls[0].function.name, "read_file")

    def test_preserves_call_ids_and_usage(self):
        response = response_from_wire(RESULT, stream=True)
        assert isinstance(response, list)
        final, usage = response
        self.assertEqual(final.choices[0].finish_reason, "tool_calls")
        self.assertEqual(final.choices[0].delta.tool_calls[0].id, "tool-call")
        self.assertEqual(usage.usage.prompt_tokens_details.cached_tokens, 3)
        self.assertEqual(usage.usage.completion_tokens_details.reasoning_tokens, 0)
        self.assertEqual(usage.usage.total_tokens, 16)

    def test_preserves_reasoning_tokens_in_usage(self):
        with_reasoning = {
            **RESULT,
            "usage": {"prompt_tokens": 10, "completion_tokens": 18, "cached_tokens": 3, "reasoning_tokens": 12},
        }
        for stream in (False, True):
            res = response_from_wire(with_reasoning, stream=stream)
            usage_obj = res[1].usage if stream else res.usage
            self.assertEqual(usage_obj.completion_tokens_details.reasoning_tokens, 12)
            self.assertEqual(usage_obj.prompt_tokens_details.cached_tokens, 3)

    def test_forwards_reasoning_effort_to_native_payload(self):
        calls = []

        class ACPBase:
            @contextmanager
            def _session(self, seconds, *, allow_file_requests):
                def send(method, params, **options):
                    calls.append((method, params))
                    return RESULT
                yield {"sessionId": "session"}, send

            def _select_requested_model(self, session, request, requested):
                pass

        cls = client_class(ACPBase, ContextVar("test", default=None), live_stream)
        c = cls()
        c._create_chat_completion(model="fixture", messages=MESSAGES, reasoning_effort="none")
        c._create_chat_completion(model="fixture", messages=MESSAGES, extra_body={"reasoning": {"enabled": True, "effort": "low"}})
        self.assertEqual(calls[0][1]["reasoningEffort"], "none")
        self.assertEqual(calls[1][1]["reasoningEffort"], "low")

    def test_profile_reasoning_defaults_off_and_honors_overrides(self):
        import os
        from unittest.mock import patch
        import providers

        profile = providers.get_provider_profile("mistral-vibe-acp")
        self.assertIsNotNone(profile)
        plugin_mod = sys.modules[profile.__class__.__module__]

        global_high_cfg = {"agent": {"reasoning_effort": "high", "reasoning_overrides": {"gpt-6.1-sol": "low"}}}
        with patch.object(plugin_mod, "_read_hermes_config_readonly", lambda: global_high_cfg):
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("HERMES_MISTRAL_VIBE_THINKING", None)
                self.assertEqual(profile.default_reasoning_config("deepseek-v4-1-flash-1017"), {"enabled": False})
                # Inherited global reasoning_effort: high -> plugin defaults to off ("none")
                self.assertEqual(
                    profile.build_api_kwargs_extras(
                        reasoning_config={"enabled": True, "effort": "high"},
                        model="deepseek-v4-1-flash-1017",
                    ),
                    ({}, {"reasoning_effort": "none"}),
                )
                # Explicit CLI/session override != global -> honored
                self.assertEqual(
                    profile.build_api_kwargs_extras(
                        reasoning_config={"enabled": True, "effort": "low"},
                        model="deepseek-v4-1-flash-1017",
                    ),
                    ({}, {"reasoning_effort": "low"}),
                )
                self.assertEqual(
                    profile.build_api_kwargs_extras(
                        reasoning_config={"enabled": True, "effort": "xhigh"},
                        model="deepseek-v4-1-flash-1017",
                    ),
                    ({}, {"reasoning_effort": "max"}),
                )

        per_model_cfg = {
            "agent": {"reasoning_effort": "high", "reasoning_overrides": {"deepseek-v4-1-flash-1017": "high"}},
        }
        with patch.object(plugin_mod, "_read_hermes_config_readonly", lambda: per_model_cfg):
            self.assertEqual(
                profile.build_api_kwargs_extras(
                    reasoning_config={"enabled": True, "effort": "high"},
                    model="deepseek-v4-1-flash-1017",
                ),
                ({}, {"reasoning_effort": "high"}),
            )

        plugin_low_cfg = {
            "agent": {"reasoning_effort": "high"},
            "plugins": {"entries": {"mistral-vibe-acp": {"settings": {"thinking": "low"}}}},
        }
        with patch.object(plugin_mod, "_read_hermes_config_readonly", lambda: plugin_low_cfg):
            self.assertEqual(profile.default_reasoning_config("deepseek-v4-1-flash-1017"), {"enabled": True, "effort": "low"})
            self.assertEqual(
                profile.build_api_kwargs_extras(
                    reasoning_config={"enabled": True, "effort": "high"},
                    model="deepseek-v4-1-flash-1017",
                ),
                ({}, {"reasoning_effort": "low"}),
            )

        follow_cfg = {
            "agent": {"reasoning_effort": "high"},
            "plugins": {"entries": {"mistral-vibe-acp": {"settings": {"thinking": "follow_hermes"}}}},
        }
        with patch.object(plugin_mod, "_read_hermes_config_readonly", lambda: follow_cfg):
            self.assertIsNone(profile.default_reasoning_config("deepseek-v4-1-flash-1017"))
            self.assertEqual(
                profile.build_api_kwargs_extras(
                    reasoning_config={"enabled": True, "effort": "high"},
                    model="deepseek-v4-1-flash-1017",
                ),
                ({}, {"reasoning_effort": "high"}),
            )

    def test_tool_only_completion_has_no_text_and_keeps_tool_finish(self):
        response = response_from_wire(RESULT, stream=False)
        assert isinstance(response, NS)
        choice = response.choices[0]
        self.assertIsNone(choice.message.content)
        self.assertEqual(choice.finish_reason, "tool_calls")

    def test_does_not_flatten_tool_results_or_replace_system_message(self):
        assistant = dict(role="assistant", tool_calls=RESULT["message"]["tool_calls"])
        tool = dict(role="tool", tool_call_id="tool-call", content="test result")
        out = prepare_messages(MESSAGES + [assistant, tool], NS)
        self.assertEqual([m.role for m in out], ["system", "user", "assistant", "tool"])
        self.assertEqual(out[0].content, "Hermes system")
        self.assertEqual(out[-2].tool_calls, assistant["tool_calls"])
        self.assertEqual(out[-1].tool_call_id, "tool-call")

    def test_expired_snapshot_does_not_break_client_creation(self):
        with TemporaryDirectory() as root:
            snapshot = Path(root) / 'runtime/provider-plugins/owned-old/_hermes_user_provider_test/mistral-vibe-acp/vibe-acp-local'
            self.assertEqual(repair_launcher(str(snapshot), '/fresh/vibe-acp-local'), '/fresh/vibe-acp-local')
            self.assertEqual(repair_launcher('/custom/vibe-acp-local', '/fresh/vibe-acp-local'), '/custom/vibe-acp-local')
            snapshot.parent.mkdir(parents=True)
            snapshot.touch()
            self.assertEqual(repair_launcher(str(snapshot), '/fresh/vibe-acp-local'), str(snapshot))

    def test_file_tool_explains_display_prefix_without_mutating_schema(self):
        class Tool:
            model_validate = staticmethod(dict)

        result = prepare_tools([TOOL], Tool)[0]
        self.assertIn('not part of the file', result['function']['description'])
        self.assertEqual(result['function']['parameters'], TOOL['function']['parameters'])
        self.assertEqual(TOOL['function']['description'], 'Read a file')

    def test_file_gutter_moves_to_metadata_without_changing_literal_file_text(self):
        numbered = json.dumps(dict(content='3|1|literal\n4|\n5|alpha', total_lines=10, next_offset=6))
        call = dict(role='assistant', tool_calls=RESULT['message']['tool_calls'])
        result = dict(role='tool', tool_call_id='tool-call', content=numbered)
        error_payload = json.dumps({'error': 'not found', 'content': '1|not a file', 'total_lines': 1})
        error = dict(role='tool', tool_call_id='tool-call', content=error_payload)
        other = dict(role='tool', tool_call_id='other', content=numbered)
        projected = prepare_messages([call, result, error, other], NS)
        page = json.loads(projected[1].content)
        self.assertEqual(page, dict(content='1|literal\n\nalpha', total_lines=10, next_offset=6, first_content_line=3))
        self.assertEqual(result['content'], numbered)
        self.assertEqual(projected[2].content, error_payload)
        self.assertEqual(projected[3].content, numbered)

    def test_unsupported_multimodal_content_does_not_silently_disappear(self):
        with self.assertRaisesRegex(ValueError, "text messages only"):
            prepare_messages([dict(role="user", content=[dict(type="image_url")])], NS)

    def test_alias_resolution_updates_warm_pool_current_value_with_resolved_model(self):
        import warm_session
        import __init__ as plugin_init

        calls = []

        class FakeWorker:
            def __init__(self, owner):
                self.session = {
                    "sessionId": "s-1",
                    "configOptions": [{
                        "id": "model",
                        "currentValue": "deepseek-v4-1-flash-1017",
                        "options": [
                            {"value": "deepseek-v4-1-flash-1017"},
                            {"value": "mistral-large-4-0"},
                        ],
                    }],
                }

            def request(self, method, params, **kwargs):
                calls.append((method, params))
                if method == "session/set_config_option":
                    self.session["configOptions"][0]["currentValue"] = params["value"]
                    return {"configOptions": self.session["configOptions"]}
                return {
                    "model": params["model"],
                    "message": {"content": "ok"},
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "cached_tokens": 0},
                    "finishReason": "stop",
                }

        worker = FakeWorker(None)

        class FakePool:
            @contextmanager
            def lease(self, key, create, deadline, sink):
                yield worker

        orig_pool = warm_session.POOL
        orig_worker = warm_session.Worker
        orig_pool_home = sys.modules["native_provider"]._pool_home
        warm_session.POOL = FakePool()
        warm_session.Worker = FakeWorker
        sys.modules["native_provider"]._pool_home = lambda: "/tmp/local"
        try:
            cls = client_class(plugin_init.VibeTransport, ContextVar("test", default=None), live_stream, warm_session)
            c = cls(acp_command="fake", acp_args=(), acp_cwd=".")
            r1 = c._create_chat_completion(model="mistral-large-4", messages=MESSAGES, stream=False)
            r2 = c._create_chat_completion(model="mistral-large-4", messages=MESSAGES, stream=False)
        finally:
            warm_session.POOL = orig_pool
            warm_session.Worker = orig_worker
            sys.modules["native_provider"]._pool_home = orig_pool_home

        self.assertEqual(r1.model, "mistral-large-4-0")
        self.assertEqual(r2.model, "mistral-large-4-0")
        set_calls = [c for c in calls if c[0] == "session/set_config_option"]
        self.assertEqual(len(set_calls), 1)
        self.assertEqual(set_calls[0][1]["value"], "mistral-large-4-0")

    def test_warm_pool_key_normalizes_model_aliases(self):
        import warm_session
        import __init__ as plugin_init

        leased_keys = []

        class FakeWorker:
            def __init__(self, owner):
                self.session = {
                    "sessionId": "s-1",
                    "configOptions": [{
                        "id": "model",
                        "currentValue": "mistral-large-4-0",
                        "options": [{"value": "mistral-large-4-0"}],
                    }],
                }

            def request(self, method, params, **kwargs):
                return {
                    "model": params["model"],
                    "message": {"content": "ok"},
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "cached_tokens": 0},
                    "finishReason": "stop",
                }

        worker = FakeWorker(None)

        class FakePool:
            @contextmanager
            def lease(self, key, create, deadline, sink):
                leased_keys.append(key)
                yield worker

        orig_pool = warm_session.POOL
        orig_worker = warm_session.Worker
        orig_pool_home = sys.modules["native_provider"]._pool_home
        warm_session.POOL = FakePool()
        warm_session.Worker = FakeWorker
        sys.modules["native_provider"]._pool_home = lambda: "/tmp/local"
        try:
            cls = client_class(plugin_init.VibeTransport, ContextVar("test", default=None), live_stream, warm_session)
            c = cls(acp_command="fake", acp_args=(), acp_cwd=".")
            c._create_chat_completion(model="mistral-large-4", messages=MESSAGES, stream=False)
            c._create_chat_completion(model="mistral-large-4-0", messages=MESSAGES, stream=False)
        finally:
            warm_session.POOL = orig_pool
            warm_session.Worker = orig_worker
            sys.modules["native_provider"]._pool_home = orig_pool_home

        self.assertEqual(len(leased_keys), 2)
        self.assertEqual(leased_keys[0], leased_keys[1])
        self.assertEqual(leased_keys[0][-1], "mistral-large-4-0")

    def test_dynamic_picker_catalog_reflects_live_changes_and_credential_invalidations(self):
        from unittest.mock import patch
        import __init__ as plugin_init
        from hermes_cli import models as hermes_models
        from hermes_cli.model_setup_flows import _plugin_flow_live_rows
        import providers

        orig_list = plugin_init.VibeTransport.list_models
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache_path = root / "provider_models_cache.json"
            cred_file = root / "whoami_cache.json"
            cred_file.write_text('{"plan": "FREE"}', encoding="utf-8")

            responses = [
                ["mistral-medium-latest", "zai-glm-5-3-flash-vibe-free"],
                ["mistral-large-4-0", "mistral-medium-latest"],
            ]
            calls = []

            def fake_list_models(self, *, timeout_seconds=15.0):
                calls.append(timeout_seconds)
                return list(responses[min(len(calls) - 1, len(responses) - 1)])

            profile = plugin_init.MistralACPProfile(
                name="mistral-vibe-acp",
                auth_type="external_process",
                process_command=plugin_init._stable_launcher_command(),
                process_args=plugin_init._client.default_args,
                picker_catalog=plugin_init._fetch_live_vibe_catalog,
                catalog_credential_files=(str(cred_file),),
                fallback_models=("fallback-model",),
            )
            plugin_init.VibeTransport.list_models = fake_list_models
            try:
                with (
                    patch.object(providers, "get_provider_profile", lambda name: profile if name == "mistral-vibe-acp" else None),
                    patch.object(hermes_models, "_provider_models_cache_path", lambda: cache_path),
                ):
                    first = hermes_models.cached_provider_model_ids("mistral-vibe-acp")
                    second = hermes_models.cached_provider_model_ids("mistral-vibe-acp", non_blocking=True)
                    # Changing a declared credential file invalidates the disk cache fingerprint
                    # and must trigger a fresh probe even with force_refresh=False.
                    cred_file.write_text('{"plan": "PRO"}', encoding="utf-8")
                    after_upgrade = hermes_models.cached_provider_model_ids("mistral-vibe-acp")
                    setup_rows, _ = _plugin_flow_live_rows(profile, "", "")
            finally:
                plugin_init.VibeTransport.list_models = orig_list

        self.assertEqual(first, ["mistral-medium-latest", "zai-glm-5-3-flash-vibe-free"])
        self.assertEqual(second, first)
        self.assertEqual(after_upgrade, ["mistral-large-4-0", "mistral-medium-latest"])
        self.assertEqual(setup_rows, ["mistral-large-4-0", "mistral-medium-latest"])
        self.assertEqual(len(calls), 3)

    def test_stable_launcher_command_maps_snapshot_to_installed_plugin(self):
        import __init__ as plugin_init

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            plugin_dir = root / "plugins" / "mistral-vibe-acp"
            snap_dir = root / "runtime" / "provider-plugins" / "owned-abc" / "_hermes_user_provider_123_mistral_vibe_acp_deadbeef" / "mistral-vibe-acp"
            plugin_dir.mkdir(parents=True)
            snap_dir.mkdir(parents=True)
            installed_bin = plugin_dir / "vibe-acp-local"
            snap_bin = snap_dir / "vibe-acp-local"
            installed_bin.write_text("#!/bin/sh\n", encoding="utf-8")
            snap_bin.write_text("#!/bin/sh\n", encoding="utf-8")

            from unittest.mock import patch
            with (
                patch.object(plugin_init, "__file__", str(snap_dir / "__init__.py")),
                patch("hermes_constants.get_hermes_home", lambda: root),
            ):
                self.assertEqual(plugin_init._stable_launcher_command(), str(installed_bin.resolve()))

    def test_dynamic_picker_catalog_returns_none_on_probe_failure(self):
        import __init__ as plugin_init

        orig_list = plugin_init.VibeTransport.list_models

        def failing_list_models(self, *, timeout_seconds=15.0):
            raise RuntimeError("not signed in")

        plugin_init.VibeTransport.list_models = failing_list_models
        try:
            self.assertIsNone(plugin_init._fetch_live_vibe_catalog(True))
        finally:
            plugin_init.VibeTransport.list_models = orig_list


class UnifiedHarnessProjectionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._injected = []
        try:
            import mistralai_vibe_local_harness.protocol  # noqa: F401
        except (ImportError, SyntaxError, OSError):
            import types

            class _Base:
                def __init__(self, **kw):
                    for k, v in kw.items():
                        setattr(self, k, v)

            proto = types.ModuleType("mistralai_vibe_local_harness.protocol")
            for name in (
                "RustAssistantMessage",
                "RustInvalidJsonToolArguments",
                "RustJsonToolArguments",
                "RustModelToolCallPart",
                "RustReasoningPart",
                "RustReasoningTextContent",
                "RustSystemMessage",
                "RustTextContentBlock",
                "RustToolMessage",
                "RustUserMessage",
                "RustToolDefinition",
                "RustCompletionResultToolCallPart",
            ):
                setattr(proto, name, type(name, (_Base,), {}))
            pkg = sys.modules.get("mistralai_vibe_local_harness")
            if pkg is None:
                pkg = types.ModuleType("mistralai_vibe_local_harness")
                sys.modules["mistralai_vibe_local_harness"] = pkg
                cls._injected.append("mistralai_vibe_local_harness")
            pkg.protocol = proto
            sys.modules["mistralai_vibe_local_harness.protocol"] = proto
            cls._injected.append("mistralai_vibe_local_harness.protocol")

    @classmethod
    def tearDownClass(cls):
        for name in reversed(cls._injected):
            sys.modules.pop(name, None)

    def test_prepare_rust_messages_and_tools(self):
        from mistralai_vibe_local_harness.protocol import (
            RustAssistantMessage,
            RustInvalidJsonToolArguments,
            RustJsonToolArguments,
            RustReasoningPart,
            RustSystemMessage,
            RustTextContentBlock,
            RustToolMessage,
            RustUserMessage,
        )

        numbered = json.dumps({"content": "1|alpha\n2|beta", "total_lines": 2})
        rows = [
            {"role": "developer", "content": "Be strict."},
            {"role": "user", "content": [{"type": "text", "text": "Read file"}]},
            {
                "role": "assistant",
                "reasoning_content": "Thinking...",
                "content": "Calling tool",
                "tool_calls": [
                    {"id": "c1", "function": {"name": "read_file", "arguments": '{"path": "a.txt"}'}},
                    {"id": "c2", "function": {"name": "bad_json", "arguments": "{broken"}},
                ],
            },
            {"role": "tool", "tool_call_id": "c1", "content": numbered},
        ]
        rust_msgs = prepare_rust_messages(rows)
        self.assertIsInstance(rust_msgs[0], RustSystemMessage)
        self.assertIsInstance(rust_msgs[1], RustUserMessage)
        self.assertIsInstance(rust_msgs[2], RustAssistantMessage)
        self.assertIsInstance(rust_msgs[2].content[0], RustReasoningPart)
        self.assertIsInstance(rust_msgs[2].content[1], RustTextContentBlock)
        self.assertIsInstance(rust_msgs[2].content[2].arguments, RustJsonToolArguments)
        self.assertIsInstance(rust_msgs[2].content[3].arguments, RustInvalidJsonToolArguments)
        self.assertIsInstance(rust_msgs[3], RustToolMessage)
        self.assertEqual(rust_msgs[3].name, "read_file")
        tool_payload = json.loads(rust_msgs[3].content[0].text)
        self.assertEqual(tool_payload, {"content": "alpha\nbeta", "total_lines": 2, "first_content_line": 1})

        rust_tools = prepare_rust_tools([TOOL])
        self.assertEqual(rust_tools[0].name, "read_file")
        self.assertIn("first_content_line", rust_tools[0].description)

    def test_wire_from_rust_result_handles_text_reasoning_and_tool_calls(self):
        from mistralai_vibe_local_harness.protocol import (
            RustCompletionResultToolCallPart,
            RustReasoningPart,
            RustReasoningTextContent,
            RustTextContentBlock,
        )

        result = NS(
            parts=[
                RustReasoningPart(content=[RustReasoningTextContent(text="step 1")]),
                RustTextContentBlock(text="hello"),
                RustCompletionResultToolCallPart(id="call_1", name="read_file", arguments_json='{"path":"x"}'),
            ],
            usage=NS(input_tokens=10, output_tokens=5, cached_input_tokens=2),
            finish_reason="tool_calls",
        )
        wire = _wire_from_rust_result(result, "mistral-large-4-0")
        self.assertEqual(wire["model"], "mistral-large-4-0")
        self.assertEqual(wire["finishReason"], "tool_calls")
        self.assertEqual(wire["usage"], {"prompt_tokens": 10, "completion_tokens": 5, "cached_tokens": 2})
        self.assertEqual(wire["message"]["reasoning_content"], "step 1")
        self.assertEqual(wire["message"]["content"], "hello")
        self.assertEqual(wire["message"]["tool_calls"][0]["id"], "call_1")

        tool_only = NS(
            parts=[RustCompletionResultToolCallPart(id="call_2", name="read_file", arguments_json="{}")],
            usage=NS(input_tokens=5, output_tokens=2, cached_input_tokens=0, reasoning_tokens=0),
            finish_reason="tool_calls",
        )
        wire_tool_only = _wire_from_rust_result(tool_only, "deepseek-v4-1-flash-1017")
        self.assertNotIn("content", wire_tool_only["message"])

        with_reasoning = NS(
            parts=[
                RustReasoningPart(content=[RustReasoningTextContent(text="step 1")]),
                RustTextContentBlock(text="hello"),
            ],
            usage=NS(input_tokens=10, output_tokens=15, cached_input_tokens=2, reasoning_tokens=9),
            finish_reason="stop",
        )
        wire_reasoning = _wire_from_rust_result(with_reasoning, "deepseek-v4-1-flash-1017")
        self.assertEqual(wire_reasoning["usage"]["reasoning_tokens"], 9)

    def test_apply_reasoning_to_route_clamps_and_turns_off_safely(self):
        from dataclasses import dataclass
        from vibe_native_completion import _apply_reasoning_to_route

        try:
            from mistralai_vibe_local_harness.vibe.completion_profile import ReasoningSupport, WireFormat
        except (ImportError, SyntaxError, OSError) as exc:
            self.skipTest(f"mistralai_vibe_local_harness unavailable in this Python: {exc}")

        @dataclass(frozen=True)
        class _FakeRoute:
            model: str = "x"
            temperature: float = 1.0
            thinking: str = "high"
            top_p: float | None = None
            reasoning: ReasoningSupport | None = None
            request_thinking: str | None = None

        can_off = _FakeRoute(reasoning=ReasoningSupport(("low", "high", "max"), can_turn_off=True))
        always_on = _FakeRoute(reasoning=ReasoningSupport(("low", "high", "max"), can_turn_off=False))
        self.assertEqual(_apply_reasoning_to_route(can_off, "none").thinking, "off")
        self.assertEqual(_apply_reasoning_to_route(always_on, "none").thinking, "low")
        self.assertEqual(_apply_reasoning_to_route(always_on, "medium").thinking, "low")
        self.assertEqual(_apply_reasoning_to_route(always_on, "xhigh").thinking, "max")
        self.assertEqual(_apply_reasoning_to_route(always_on, "high").thinking, "high")


class UnifiedExtensionTest(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls._injected = []
        import types

        def ensure_mod(name, attrs=None):
            if name in sys.modules:
                return sys.modules[name]
            mod = types.ModuleType(name)
            for k, v in (attrs or {}).items():
                setattr(mod, k, v)
            sys.modules[name] = mod
            cls._injected.append(name)
            return mod

        try:
            import acp  # noqa: F401
            import acp.schema  # noqa: F401
            import mistralai.client.chat  # noqa: F401
            import mistralai_vibe_local_harness.vibe._completion  # noqa: F401
            import vibe.acp.exceptions  # noqa: F401
            import vibe.core.tools.mcp.registry  # noqa: F401
        except (ImportError, SyntaxError, OSError):
            class _InvalidRequestError(Exception):
                pass

            class _RequestError(Exception):
                @staticmethod
                def method_not_found(method):
                    return _RequestError(method)

            class _Chat:
                async def stream_async(self, *args, **kwargs):
                    return kwargs

                async def complete_async(self, *args, **kwargs):
                    return kwargs

            class _ProviderAuthRequired:
                def __init__(self, message="auth required"):
                    self.message = message

            class _MCPRegistry:
                async def get_tools_async(self, *args, **kwargs):
                    return {"should_not_run": True}

            class _RustBase:
                def __init__(self, **kw):
                    for k, v in kw.items():
                        setattr(self, k, v)

            def _rust_cls(name):
                return type(name, (_RustBase,), {})

            ensure_mod("acp", {"RequestError": _RequestError})
            ensure_mod("acp.schema", {
                "AgentMessageChunk": lambda **kw: NS(**kw),
                "AgentThoughtChunk": lambda **kw: NS(**kw),
                "TextContentBlock": lambda **kw: NS(**kw),
            })
            ensure_mod("mistralai")
            ensure_mod("mistralai.client")
            ensure_mod("mistralai.client.chat", {"Chat": _Chat})
            ensure_mod("mistralai_vibe_local_harness")
            ensure_mod("mistralai_vibe_local_harness.protocol", {
                "RustAssistantMessage": _rust_cls("RustAssistantMessage"),
                "RustInvalidJsonToolArguments": _rust_cls("RustInvalidJsonToolArguments"),
                "RustJsonToolArguments": _rust_cls("RustJsonToolArguments"),
                "RustModelToolCallPart": _rust_cls("RustModelToolCallPart"),
                "RustReasoningPart": _rust_cls("RustReasoningPart"),
                "RustReasoningTextContent": _rust_cls("RustReasoningTextContent"),
                "RustSystemMessage": _rust_cls("RustSystemMessage"),
                "RustTextContentBlock": _rust_cls("RustTextContentBlock"),
                "RustToolMessage": _rust_cls("RustToolMessage"),
                "RustUserMessage": _rust_cls("RustUserMessage"),
                "RustToolDefinition": _rust_cls("RustToolDefinition"),
                "RustCompletionResultToolCallPart": _rust_cls("RustCompletionResultToolCallPart"),
            })
            ensure_mod("mistralai_vibe_local_harness.vibe")
            ensure_mod("mistralai_vibe_local_harness.vibe._completion", {
                "credential_rejection": lambda f: getattr(f, "rejection", None),
            })
            ensure_mod("mistralai_vibe_local_harness.vibe._credential_wait", {
                "resolve_credential": None,
            })
            ensure_mod("mistralai_vibe_local_harness.vibe._credentials", {
                "ProviderAuthRequired": _ProviderAuthRequired,
            })
            ensure_mod("mistralai_vibe_local_harness.vibe.adapters")
            ensure_mod("mistralai_vibe_local_harness.vibe.adapters._provider_failure", {
                "read_provider_failure": lambda exc: getattr(exc, "failure", NS(stalled=False, message=str(exc), rejection=None)),
            })
            ensure_mod("mistralai_vibe_local_harness.vibe.adapters.mistral", {
                "execute_mistral_completion": None,
            })
            ensure_mod("vibe")
            ensure_mod("vibe.acp")
            ensure_mod("vibe.acp.exceptions", {"InvalidRequestError": _InvalidRequestError})
            ensure_mod("vibe.core")
            ensure_mod("vibe.core.config", {"DEFAULT_MISTRAL_API_ENV_KEY": "MISTRAL_API_KEY"})
            ensure_mod("vibe.core.tools")
            ensure_mod("vibe.core.tools.mcp")
            ensure_mod("vibe.core.tools.mcp.registry", {"MCPRegistry": _MCPRegistry})

    @classmethod
    def tearDownClass(cls):
        for name in reversed(cls._injected):
            sys.modules.pop(name, None)

    async def test_unified_extension_streams_injects_tool_choice_and_retries_401(self):
        from dataclasses import dataclass
        import mistralai.client.chat as chat_mod
        import mistralai_vibe_local_harness.vibe._credential_wait as cred_wait
        import mistralai_vibe_local_harness.vibe.adapters.mistral as mistral_mod
        from mistralai_vibe_local_harness.protocol import RustTextContentBlock
        from vibe_native_completion import _install_unified, METHOD

        @dataclass(frozen=True)
        class _Route:
            temperature: float = 0.2
            top_p: float | None = None

        @dataclass(frozen=True)
        class _Cfg:
            credentials: Any
            active_model: _Route
            max_tokens: int = 4096
            timeout_s: float = 120.0
            stream_idle_timeout_s: float = 300.0
            retry_max_elapsed_time_s: float = 300.0
            credential_wait_s: float = 30.0
            completion_metadata: Any = lambda kind, idx: {"kind": kind, "idx": idx}

        class FakeAgent:
            pass

        orig_resolve = cred_wait.resolve_credential
        orig_exec = mistral_mod.execute_mistral_completion
        orig_chat_stream = chat_mod.Chat.stream_async
        orig_chat_complete = chat_mod.Chat.complete_async

        async def stub_stream_async(self, *args, **kwargs):
            return kwargs

        async def stub_complete_async(self, *args, **kwargs):
            return kwargs

        chat_mod.Chat.stream_async = stub_stream_async
        chat_mod.Chat.complete_async = stub_complete_async

        rejected = []

        class FakeCreds:
            def __init__(self):
                self.revs = [NS(revision=1, token="stale", aws=None), NS(revision=2, token="fresh", aws=None)]

            async def reject(self, *, observed_revision, reason):
                rejected.append((observed_revision, reason))

        creds = FakeCreds()

        async def fake_resolve(_provider, wait_s, notices):
            return creds.revs.pop(0)

        seen_tool_choices = []

        async def fake_exec(messages, tools, cfg, cred, route, *, stream, metadata, on_delta):
            seen_tool_choices.append(await chat_mod.Chat.__new__(chat_mod.Chat).stream_async())
            if cred.revision == 1:
                try:
                    from mistralai_vibe_local_harness.vibe.adapters._provider_failure import ProviderStreamError
                    raise ProviderStreamError("401 unauthorized", status=401)
                except ImportError:
                    err = RuntimeError("401 unauthorized")
                    err.failure = NS(stalled=False, message="unauthorized", rejection="http_unauthorized")
                    raise err
            if on_delta is not None:
                await on_delta(NS(text=None, reasoning="think", tool_call=None))
                await on_delta(NS(text="hi", reasoning=None, tool_call=None))
            return NS(
                parts=[RustTextContentBlock(text="hi")],
                usage=NS(input_tokens=3, output_tokens=2, cached_input_tokens=0),
                finish_reason="stop",
            )

        cred_wait.resolve_credential = fake_resolve
        mistral_mod.execute_mistral_completion = fake_exec
        try:
            _install_unified(FakeAgent)
            _install_unified(FakeAgent)  # Verify idempotent Chat monkey-patch
            self.assertIs(chat_mod.Chat.stream_async._hermes_tool_choice_patched, True)

            updates = []

            async def session_update(*, session_id, update):
                updates.append((session_id, update))

            adapter = NS(
                config=NS(
                    get_active_model=lambda: NS(alias="mistral-large-4-0"),
                    resolve_model_name=lambda n: "mistral-large-4-0" if n == "mistral-large-4" else n,
                    get_provider_for_model=lambda m: NS(name="mistral", api_key_env_var="MISTRAL_API_KEY"),
                ),
                _adapter_config=_Cfg(credentials=creds, active_model=_Route()),
            )
            host = NS(_adapters={"sess-1": adapter})
            agent = FakeAgent()
            agent._get_session = lambda sid: NS(id=sid)
            agent._harness_host = NS(services=NS(open_sessions=NS(_hosts=[host])))
            agent.client = NS(session_update=session_update)

            wire = await agent.ext_method(METHOD, {
                "sessionId": "sess-1",
                "model": "mistral-large-4",
                "messages": [{"role": "user", "content": "hi"}],
                "tools": [TOOL],
                "toolChoice": "required",
                "stream": True,
            })
        finally:
            cred_wait.resolve_credential = orig_resolve
            mistral_mod.execute_mistral_completion = orig_exec
            chat_mod.Chat.stream_async = orig_chat_stream
            chat_mod.Chat.complete_async = orig_chat_complete

        self.assertEqual(rejected, [(1, "http_unauthorized")])
        self.assertEqual(seen_tool_choices, [{"tool_choice": "any"}, {"tool_choice": "any"}])
        self.assertEqual(wire["model"], "mistral-large-4-0")
        self.assertEqual(wire["message"]["content"], "hi")
        self.assertEqual([u.session_update for _, u in updates], ["agent_thought_chunk", "agent_message_chunk"])
