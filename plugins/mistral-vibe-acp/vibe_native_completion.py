"""Opt-in structured completion on the already-authenticated Vibe ACP session."""
import asyncio
from contextlib import aclosing
from contextvars import ContextVar
from dataclasses import replace
import json
from time import perf_counter
from uuid import uuid4
from weakref import WeakValueDictionary

METHOD = "hermes/v1/complete"


def file_result_for_model(raw):
    """Re-encode the read_file display gutter as range metadata, not file text."""
    if not isinstance(raw, str):
        return raw
    try:
        result = json.loads(raw)
    except ValueError:
        return raw
    if (not isinstance(result, dict) or result.get("error") or result.get("success") is False
            or type(result.get("total_lines")) is not int or not isinstance(result.get("content"), str)
            or "first_content_line" in result):
        return raw
    parsed = [line.partition("|") for line in result["content"].split("\n")]
    prefix = parsed[0][0]
    if not prefix.isascii() or not prefix.isdecimal() or len(prefix) > 12:
        return raw
    start = int(prefix)
    if start < 1 or any(number != str(i) or not sep for i, (number, sep, _) in enumerate(parsed, start)):
        return raw
    # This is only the provider's projection. Hermes retains the original
    # numbered result, pagination, truncation markers and all other fields.
    result["content"] = "\n".join(text for _, _, text in parsed)
    result["first_content_line"] = start
    return json.dumps(result, ensure_ascii=False)


def prepare_messages(rows, message_type):
    messages = []
    tool_names = {}
    for row in rows:
        role = row["role"]
        content = row.get("content")
        if role == "assistant":
            for call in row.get("tool_calls") or ():
                if isinstance(call, dict) and isinstance(call.get("id"), str):
                    tool_names[call["id"]] = (call.get("function") or {}).get("name")
        elif role == "tool" and tool_names.get(row.get("tool_call_id")) == "read_file":
            content = file_result_for_model(content)
        if isinstance(content, list):
            if any(not isinstance(p, dict) or p.get("type") != "text" for p in content):
                raise ValueError("Hermes native Vibe mode currently supports text messages only")
            content = "\n".join(p["text"] for p in content)
        if content is not None and not isinstance(content, str):
            raise ValueError("Invalid message content")
        messages.append(message_type(
            role="system" if role == "developer" else role,
            content=content,
            name=row.get("name"),
            tool_call_id=row.get("tool_call_id"),
            tool_calls=row.get("tool_calls"),
            reasoning_content=row.get("reasoning_content") or row.get("reasoning"),
        ))
    return messages


def prepare_rust_messages(rows):
    """Project Hermes chat rows into Unified Harness RustMessage objects."""
    from mistralai_vibe_local_harness.protocol import (
        RustAssistantMessage,
        RustInvalidJsonToolArguments,
        RustJsonToolArguments,
        RustModelToolCallPart,
        RustReasoningPart,
        RustReasoningTextContent,
        RustSystemMessage,
        RustTextContentBlock,
        RustToolMessage,
        RustUserMessage,
    )

    messages = []
    tool_names = {}
    for row in rows:
        role = row["role"]
        content = row.get("content")
        if role == "assistant":
            for call in row.get("tool_calls") or ():
                if isinstance(call, dict) and isinstance(call.get("id"), str):
                    tool_names[call["id"]] = (call.get("function") or {}).get("name")
        elif role == "tool" and tool_names.get(row.get("tool_call_id")) == "read_file":
            content = file_result_for_model(content)
        if isinstance(content, list):
            if any(not isinstance(p, dict) or p.get("type") != "text" for p in content):
                raise ValueError("Hermes native Vibe mode currently supports text messages only")
            content = "\n".join(p["text"] for p in content)
        if content is not None and not isinstance(content, str):
            raise ValueError("Invalid message content")

        if role in ("system", "developer"):
            if content:
                messages.append(RustSystemMessage(content=[RustTextContentBlock(text=content)]))
        elif role == "user":
            messages.append(RustUserMessage(content=[RustTextContentBlock(text=content or "")]))
        elif role == "assistant":
            parts = []
            reasoning = row.get("reasoning_content") or row.get("reasoning")
            if isinstance(reasoning, str) and reasoning:
                parts.append(RustReasoningPart(content=[RustReasoningTextContent(text=reasoning)]))
            if content:
                parts.append(RustTextContentBlock(text=content))
            for call in row.get("tool_calls") or ():
                fn = call.get("function") or {}
                call_id = call.get("id")
                name = fn.get("name")
                raw_args = fn.get("arguments")
                if not call_id or not name:
                    raise ValueError("Assistant tool call missing id or name")
                if isinstance(raw_args, dict):
                    raw_str = json.dumps(raw_args, separators=(",", ":"))
                    parsed_args = RustJsonToolArguments(raw=raw_str, value=raw_args)
                elif isinstance(raw_args, str):
                    try:
                        decoded = json.loads(raw_args) if raw_args else {}
                    except ValueError as exc:
                        parsed_args = RustInvalidJsonToolArguments(raw=raw_args, error=str(exc))
                    else:
                        if isinstance(decoded, dict):
                            parsed_args = RustJsonToolArguments(raw=raw_args or "{}", value=decoded)
                        else:
                            parsed_args = RustInvalidJsonToolArguments(
                                raw=raw_args, error="Tool arguments must be a JSON object"
                            )
                else:
                    parsed_args = RustJsonToolArguments(raw="{}", value={})
                parts.append(RustModelToolCallPart(id=call_id, name=name, arguments=parsed_args))
            messages.append(RustAssistantMessage(content=parts))
        elif role == "tool":
            call_id = row.get("tool_call_id") or ""
            name = row.get("name") or tool_names.get(call_id) or "tool"
            messages.append(RustToolMessage(
                tool_call_id=call_id,
                name=name,
                outcome="success",
                content=[RustTextContentBlock(text=content or "")],
            ))
        else:
            raise ValueError(f"Unsupported message role: {role!r}")
    return messages


def prepare_tools(rows, tool_type):
    tools = []
    for row in rows:
        function = row.get("function") or {}
        if function.get("name") == "read_file":
            description = (function.get("description") or "") + (
                " When first_content_line is present, the content field has no display gutter;"
                " use first_content_line as its starting line number. Otherwise, the LINE_NUM|"
                " prefix is metadata, not part of the file; omit it when returning the contents."
            )
            row = {**row, "function": {**function, "description": description}}
        tools.append(tool_type.model_validate(row))
    return tools


def prepare_rust_tools(rows):
    """Project OpenAI tool schemas into Unified Harness RustToolDefinition objects."""
    from mistralai_vibe_local_harness.protocol import RustToolDefinition

    tools = []
    for row in rows:
        function = row.get("function") or {}
        description = function.get("description") or ""
        if function.get("name") == "read_file":
            description = description + (
                " When first_content_line is present, the content field has no display gutter;"
                " use first_content_line as its starting line number. Otherwise, the LINE_NUM|"
                " prefix is metadata, not part of the file; omit it when returning the contents."
            )
        tools.append(RustToolDefinition(
            name=function["name"],
            description=description,
            parameters=function.get("parameters") or {"type": "object", "properties": {}},
        ))
    return tools


def _find_unified_adapter(agent, session_id):
    harness_host = getattr(agent, "_harness_host", None)
    services = getattr(harness_host, "services", None)
    open_sessions = getattr(services, "open_sessions", None)
    if open_sessions is None:
        return None
    for host in getattr(open_sessions, "_hosts", ()):
        adapter = getattr(host, "_adapters", {}).get(session_id)
        if adapter is not None:
            return adapter
    return None


def _wire_from_rust_result(result, model_alias):
    from mistralai_vibe_local_harness.protocol import (
        RustCompletionResultToolCallPart,
        RustReasoningPart,
        RustTextContentBlock,
    )

    text_chunks = []
    reasoning_chunks = []
    tool_calls = []
    for part in result.parts:
        if isinstance(part, RustTextContentBlock):
            if part.text:
                text_chunks.append(part.text)
        elif isinstance(part, RustReasoningPart):
            for inner in part.content:
                inner_text = getattr(inner, "text", None)
                if inner_text:
                    reasoning_chunks.append(inner_text)
        elif isinstance(part, RustCompletionResultToolCallPart):
            tool_calls.append({
                "id": part.id,
                "type": "function",
                "function": {"name": part.name, "arguments": part.arguments_json},
            })

    text = "".join(text_chunks)
    reply = {}
    if text:
        reply["content"] = text
    elif not tool_calls and not reasoning_chunks:
        reply["content"] = ""
    if reasoning_chunks:
        reply["reasoning_content"] = "".join(reasoning_chunks)
    if tool_calls:
        reply["tool_calls"] = tool_calls

    usage = {
        "prompt_tokens": result.usage.input_tokens,
        "completion_tokens": result.usage.output_tokens,
        "cached_tokens": result.usage.cached_input_tokens,
    }
    reasoning_tokens = getattr(result.usage, "reasoning_tokens", 0) or 0
    if reasoning_tokens:
        usage["reasoning_tokens"] = reasoning_tokens
    return dict(
        message=reply,
        model=model_alias,
        usage=usage,
        finishReason=result.finish_reason,
    )


def _apply_reasoning_to_route(route, requested_effort):
    """Apply a Hermes reasoning/thinking effort onto Vibe's LocalModelRoute.

    Uses Vibe's own ``fit_reasoning`` when the harness exposes it; otherwise
    falls back to an equivalent local clamp so a harness reshuffle degrades the
    requested level instead of failing the whole completion.
    """
    if requested_effort is None:
        return route

    norm = str(requested_effort).strip().lower()
    if not norm:
        return route
    off = norm in ("none", "off", "false", "disabled")
    support = getattr(route, "reasoning", None)
    levels = tuple(getattr(support, "levels", ()) or ())

    helpers = None
    try:
        from vibe_compat import reasoning_helpers
        helpers = reasoning_helpers()
    except Exception:
        helpers = None
    if helpers is None:
        try:
            from mistralai_vibe_local_harness.vibe.completion_profile import (
                WireFormat,
                fit_reasoning,
                request_reasoning,
            )
        except Exception:
            helpers = None
        else:
            helpers = (WireFormat, fit_reasoning, request_reasoning)

    if helpers is not None:
        WireFormat, fit_reasoning, request_reasoning = helpers
        if off:
            target = request_reasoning(WireFormat.MISTRAL, "off", support, None)
            thinking = target if target is not None else "off"
        else:
            norm = {"minimal": "low", "xhigh": "max", "ultra": "max"}.get(norm, norm)
            if support is not None:
                thinking = "off" if not levels else fit_reasoning(norm, support)
            else:
                thinking = norm
        return replace(route, thinking=thinking, request_thinking=None)

    # Fallback: no harness helpers. Mirror the same rules from the ladder alone.
    from vibe_compat import clamp_level
    if off:
        if support is None:
            thinking = "off"
        elif getattr(support, "can_turn_off", False):
            thinking = "off"
        else:
            thinking = levels[0] if levels else "off"
    else:
        norm = {"minimal": "low", "xhigh": "max", "ultra": "max"}.get(norm, norm)
        if support is None:
            thinking = norm
        else:
            thinking = "off" if not levels else clamp_level(norm, levels)
    return replace(route, thinking=thinking, request_thinking=None)


def install(agent_class, generation=None):
    """Install the native-completion seam for the detected integration generation."""
    if generation is None:
        try:
            from vibe_compat import cached_report
            generation = cached_report().generation
        except Exception:
            generation = None
    if generation is None:
        try:
            from vibe.app_server._legacy_session_runtime import LegacySessionRuntimeController
        except ModuleNotFoundError:
            generation = "unified"
        else:
            _install_legacy(agent_class, LegacySessionRuntimeController)
            return
    if generation == "legacy":
        from vibe.app_server._legacy_session_runtime import LegacySessionRuntimeController
        _install_legacy(agent_class, LegacySessionRuntimeController)
    else:
        _install_unified(agent_class)


def _install_unified(agent_class):
    from acp import RequestError
    from acp.schema import AgentMessageChunk, AgentThoughtChunk, TextContentBlock
    from mistralai.client.chat import Chat
    from mistralai_vibe_local_harness.vibe._credential_wait import resolve_credential
    from mistralai_vibe_local_harness.vibe._credentials import ProviderAuthRequired
    from mistralai_vibe_local_harness.vibe.adapters._provider_failure import read_provider_failure
    from mistralai_vibe_local_harness.vibe.adapters.mistral import execute_mistral_completion
    from vibe.acp.exceptions import InvalidRequestError
    from vibe.core.config import DEFAULT_MISTRAL_API_ENV_KEY
    from vibe.core.tools.mcp.registry import MCPRegistry
    from vibe_compat import credential_rejection

    tool_choice_ctx = ContextVar("hermes_mistral_tool_choice", default=None)
    if not getattr(Chat.stream_async, "_hermes_tool_choice_patched", False):
        orig_stream_async = Chat.stream_async
        orig_complete_async = Chat.complete_async

        async def stream_async_with_choice(self, *args, **kwargs):
            if (tc := tool_choice_ctx.get()) is not None and "tool_choice" not in kwargs:
                kwargs["tool_choice"] = tc
            return await orig_stream_async(self, *args, **kwargs)

        async def complete_async_with_choice(self, *args, **kwargs):
            if (tc := tool_choice_ctx.get()) is not None and "tool_choice" not in kwargs:
                kwargs["tool_choice"] = tc
            return await orig_complete_async(self, *args, **kwargs)

        stream_async_with_choice._hermes_tool_choice_patched = True
        complete_async_with_choice._hermes_tool_choice_patched = True
        stream_async_with_choice._hermes_tool_choice_ctx = tool_choice_ctx
        complete_async_with_choice._hermes_tool_choice_ctx = tool_choice_ctx
        Chat.stream_async = stream_async_with_choice
        Chat.complete_async = complete_async_with_choice
    else:
        tool_choice_ctx = Chat.stream_async._hermes_tool_choice_ctx

    original_extension = getattr(agent_class, "ext_method", None)

    async def extension(self, method, params):
        if method != METHOD:
            if original_extension is None:
                raise RequestError.method_not_found(f"_{method}")
            return await original_extension(self, method, params)

        session = self._get_session(params.get("sessionId"))
        adapter = _find_unified_adapter(self, session.id)
        if adapter is None:
            raise InvalidRequestError("Hermes native completion requires Vibe's Unified session adapter")

        config_schema = getattr(adapter, "config", None)
        if config_schema is None:
            raise InvalidRequestError(
                "Vibe changed its session adapter shape (no 'config'); update mistral-vibe-acp."
            )
        model = config_schema.get_active_model()
        requested_model = params.get("model")
        if requested_model is not None and config_schema.resolve_model_name(requested_model) != model.alias:
            raise InvalidRequestError("Vibe runtime did not activate the requested model")

        provider = config_schema.get_provider_for_model(model)
        if provider.name != "mistral" or provider.api_key_env_var != DEFAULT_MISTRAL_API_ENV_KEY:
            raise InvalidRequestError("Hermes native completion requires Vibe's standard Mistral sign-in")

        try:
            messages = prepare_rust_messages(params["messages"])
            tools = prepare_rust_tools(params.get("tools") or [])
            choice = params.get("toolChoice")
            if isinstance(choice, dict):
                name = choice["function"]["name"]
                if not any(tool.name == name for tool in tools):
                    raise ValueError("Requested tool was not supplied")
                choice = {"type": "function", "function": {"name": name}}
            elif choice not in (None, "none", "auto", "required", "any"):
                raise ValueError("Unsupported tool choice")
            if choice == "required":
                choice = "any"
        except (KeyError, TypeError, ValueError) as exc:
            raise InvalidRequestError(str(exc)) from exc

        base_cfg = getattr(adapter, "_adapter_config", None)
        if base_cfg is None:
            raise InvalidRequestError(
                "Vibe changed its session adapter shape (no '_adapter_config'); update mistral-vibe-acp."
            )
        idle_seconds = 35.0
        route = base_cfg.active_model
        if params.get("temperature") is not None:
            temp = params["temperature"]
            route = replace(route, temperature=temp, top_p=None if temp != route.temperature else route.top_p)
        if params.get("reasoningEffort") is not None:
            route = _apply_reasoning_to_route(route, params.get("reasoningEffort"))

        call_cfg = replace(
            base_cfg,
            active_model=route,
            max_tokens=params.get("maxTokens") if params.get("maxTokens") is not None else base_cfg.max_tokens,
            timeout_s=min(base_cfg.timeout_s, idle_seconds),
            stream_idle_timeout_s=idle_seconds,
            # Let Hermes's own outer retry loop handle transient errors rather than
            # blocking inside a 300s backoff loop that trips Hermes's 120s lease deadline.
            retry_max_elapsed_time_s=0.0,
        )

        async def _noop_retry(_retry):
            return None

        credential = await resolve_credential(
            call_cfg.credentials, wait_s=min(call_cfg.credential_wait_s, 15.0), notices=_noop_retry
        )
        if isinstance(credential, ProviderAuthRequired):
            raise InvalidRequestError(credential.message)

        metadata = (
            call_cfg.completion_metadata("agent", 0)
            if call_cfg.completion_metadata is not None
            else {}
        )
        metadata = {**metadata, "message_id": str(uuid4())}

        message_id = str(uuid4())
        stream_mode = bool(params.get("stream"))
        streamed_text = []

        async def on_delta(delta):
            if not stream_mode:
                return
            if delta.text:
                streamed_text.append(delta.text)
                await self.client.session_update(
                    session_id=session.id,
                    update=AgentMessageChunk(
                        session_update="agent_message_chunk",
                        message_id=message_id,
                        content=TextContentBlock(type="text", text=delta.text),
                    ),
                )
            elif delta.reasoning or delta.tool_call:
                await self.client.session_update(
                    session_id=session.id,
                    update=AgentThoughtChunk(
                        session_update="agent_thought_chunk",
                        message_id=message_id,
                        content=TextContentBlock(type="text", text="inference in progress"),
                    ),
                )

        async def run_once(cred):
            token = tool_choice_ctx.set(choice if tools else None)
            try:
                return await execute_mistral_completion(
                    messages,
                    tools,
                    call_cfg,
                    cred,
                    route,
                    stream=stream_mode,
                    metadata=metadata,
                    on_delta=on_delta if stream_mode else None,
                )
            finally:
                tool_choice_ctx.reset(token)

        try:
            try:
                result = await run_once(credential)
            except Exception as exc:
                if streamed_text or credential_rejection(
                    read_provider_failure(exc), credential
                ) != "http_unauthorized":
                    raise
                await call_cfg.credentials.reject(
                    observed_revision=credential.revision, reason="http_unauthorized"
                )
                replacement = await resolve_credential(
                    call_cfg.credentials, wait_s=min(call_cfg.credential_wait_s, 15.0), notices=_noop_retry
                )
                if (
                    isinstance(replacement, ProviderAuthRequired)
                    or replacement.revision == credential.revision
                ):
                    raise
                result = await run_once(replacement)
        except InvalidRequestError:
            raise
        except Exception as exc:
            failure = read_provider_failure(exc)
            if failure.stalled:
                raise InvalidRequestError("Mistral Vibe sent no completion progress for 35 seconds") from exc
            raise InvalidRequestError(failure.message or str(exc)) from exc

        wire = _wire_from_rust_result(result, model.alias)
        # Preserve exact match between streamed text and final text when streaming ran
        if stream_mode and not streamed_text and wire["message"].get("content") == " ":
            wire["message"].pop("content", None)
        return wire

    async def reject_prompt(self, *args, **kwargs):
        raise InvalidRequestError("The Vibe agent loop is disabled: Hermes owns the tool loop")

    async def no_vibe_mcp_tools(self, *args, **kwargs):
        return {}

    MCPRegistry.get_tools_async = no_vibe_mcp_tools
    agent_class.ext_method = extension
    agent_class.prompt = reject_prompt


def _install_legacy(agent_class, legacy_controller_cls):
    from acp import RequestError
    from acp.schema import AgentMessageChunk, AgentThoughtChunk, TextContentBlock
    from vibe.acp.exceptions import InvalidRequestError
    from vibe.core.config import DEFAULT_MISTRAL_API_ENV_KEY
    from vibe.core.tools.mcp.registry import MCPRegistry
    from vibe.core.types import AvailableTool, LLMMessage

    loops = WeakValueDictionary()
    original_open = legacy_controller_cls._open_runtime
    original_extension = getattr(agent_class, "ext_method", None)

    async def open_runtime(self, *args, **kwargs):
        opened = await original_open(self, *args, **kwargs)
        loop = opened.agent_loop
        loops[loop.session_id] = loop
        return opened

    async def extension(self, method, params):
        if method != METHOD:
            if original_extension is None:
                raise RequestError.method_not_found(f"_{method}")
            return await original_extension(self, method, params)
        session = self._get_session(params.get("sessionId"))
        loop = loops.get(session.id)
        if loop is None:
            raise InvalidRequestError("Hermes native completion requires Vibe's Python session runtime")
        model = loop.config.get_active_model()
        if params.get("model") not in (None, model.alias):
            raise InvalidRequestError("Vibe runtime did not activate the requested model")
        provider = loop.config.get_provider_for_model(model)
        if provider.name != "mistral" or provider.api_key_env_var != DEFAULT_MISTRAL_API_ENV_KEY:
            raise InvalidRequestError("Hermes native completion requires Vibe's standard Mistral sign-in")
        try:
            messages = prepare_messages(params["messages"], LLMMessage)
            tools = prepare_tools(params.get("tools") or [], AvailableTool)
            choice = params.get("toolChoice")
            if isinstance(choice, dict):
                name = choice["function"]["name"]
                choice = next((tool for tool in tools if tool.function.name == name), None)
                if choice is None:
                    raise ValueError("Requested tool was not supplied")
            elif choice not in (None, "none", "auto", "required", "any"):
                raise ValueError("Unsupported tool choice")
            if choice == "required":
                choice = "any"
        except (KeyError, TypeError, ValueError) as exc:
            raise InvalidRequestError(str(exc)) from exc
        # Use the authenticated runtime's backend and ordinary request builders.
        # Do not append to its conversation or dispatch through its agent loop.
        metadata = loop._build_backend_metadata("main_call").model_dump(exclude_none=True)
        metadata["message_id"] = str(uuid4())
        request = dict(model=model, messages=messages, tools=tools or None, tool_choice=choice,
                       temperature=params.get("temperature", model.temperature),
                       max_tokens=params.get("maxTokens"), extra_headers=loop._get_extra_headers(provider),
                       metadata=metadata)
        started = perf_counter()
        idle_seconds = 35.0  # Bound silent vendor retries; streamed progress has a fresh window.
        try:
            if params.get("stream"):
                result = None
                message_id = str(uuid4())
                async with aclosing(loop.backend.complete_streaming(**request)) as chunks:
                    async with asyncio.timeout(idle_seconds) as watchdog:
                        async for part in chunks:
                            message = part.message
                            if message.content or message.reasoning_content or message.tool_calls:
                                watchdog.reschedule(asyncio.get_running_loop().time() + idle_seconds)
                            if text := message.content:
                                await self.client.session_update(session_id=session.id, update=AgentMessageChunk(
                                    session_update="agent_message_chunk", message_id=message_id,
                                    content=TextContentBlock(type="text", text=text),
                                ))
                            elif message.reasoning_content or message.tool_calls:
                                # The parent treats this as progress, not user-visible text.
                                await self.client.session_update(session_id=session.id, update=AgentThoughtChunk(
                                    session_update="agent_thought_chunk", message_id=message_id,
                                    content=TextContentBlock(type="text", text="inference in progress"),
                                ))
                            result = part if result is None else result + part
            else:
                async with asyncio.timeout(idle_seconds):
                    result = await loop.backend.complete(**request)
        except TimeoutError as exc:
            raise InvalidRequestError("Mistral Vibe sent no completion progress for 35 seconds") from exc
        if result is None or result.usage is None:
            raise InvalidRequestError("Vibe backend returned no accounted completion")
        loop._update_stats(usage=result.usage, time_seconds=perf_counter() - started)
        reply = result.message.model_dump(include={"content", "reasoning_content", "tool_calls"}, exclude_none=True)
        return dict(message=reply, model=model.alias, usage=result.usage.model_dump(),
                    finishReason=result.stop.reason if result.stop else None)

    async def reject_prompt(self, *args, **kwargs):
        raise InvalidRequestError("The Vibe agent loop is disabled: Hermes owns the tool loop")

    async def no_vibe_mcp_tools(self, *args, **kwargs):
        # Discovery can start a configured stdio server even without a tool call.
        # All MCP processes and tools for this chat belong to Hermes instead.
        return {}

    legacy_controller_cls._open_runtime = open_runtime
    MCPRegistry.get_tools_async = no_vibe_mcp_tools
    agent_class.ext_method = extension
    agent_class.prompt = reject_prompt
