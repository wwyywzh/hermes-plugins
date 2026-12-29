"""A structured Hermes model provider over Mistral Vibe's local ACP process."""
from contextvars import ContextVar
import importlib.util
import logging
import os
from pathlib import Path
import sys

from agent.acp_client import ACPClient
from providers import register_provider
from providers.base import ProviderProfile

log = logging.getLogger(__name__)


def _stable_launcher_command() -> str:
    """Stable launcher path in $HERMES_HOME/plugins when available, else snapshot path.

    Keeping ``process_command`` off the per-process ``runtime/provider-plugins/owned-*``
    snapshot directory keeps ``_credential_fingerprint`` stable across processes while
    ``VibeTransport`` still launches from the active snapshot tree.
    """
    snapshot = Path(__file__).with_name('vibe-acp-local').resolve()
    parts = snapshot.parts
    if (len(parts) >= 6 and parts[-6:-4] == ('runtime', 'provider-plugins')
            and parts[-4].startswith(('owned-', 'unswept-'))
            and parts[-3].startswith('_hermes_user_provider_')):
        try:
            from hermes_constants import get_hermes_home
            home = get_hermes_home()
        except Exception:
            home = Path.home() / '.hermes'
        for candidate in (
            home / 'plugins' / parts[-2] / parts[-1],
            home / 'plugins' / 'model-providers' / parts[-2] / parts[-1],
        ):
            if candidate.exists():
                return str(candidate.resolve())
    return str(snapshot)


def _load_sibling(name):
    spec = importlib.util.spec_from_file_location(f'{__name__}.{name}', Path(__file__).with_name(f'{name}.py'))
    if spec is None or spec.loader is None:
        raise ImportError(f'Cannot load Mistral ACP component: {name}')
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # This plugin's own namespace only.
    spec.loader.exec_module(module)
    return module


class VibeTransport(ACPClient):
    default_command = str(Path(__file__).with_name('vibe-acp-local').resolve())
    default_args = ('--hermes-native',)
    marker_base_url = 'process://mistral-vibe-native'
    placeholder_model = 'mistral-vibe-acp'
    label = 'Mistral Vibe ACP'
    missing_command_hint = (
        'Mistral Vibe is not installed. Install it with: uv tool install mistral-vibe '
        '(any release that keeps the integration seams intact).'
    )
    auth_required_hint = 'Sign in using the Mistral Vibe CLI: vibe --setup.'

    _MODEL_ALIAS_FALLBACKS = {'mistral-large-4': 'mistral-large-4-0'}

    def _spawn(self):
        process = super()._spawn()
        if (stream := _STREAM.get()) is not None:
            stream.attach(process.terminate)
        return process

    @staticmethod
    def _model_option(result):
        return next((item for item in (result or {}).get('configOptions', [])
                     if isinstance(item, dict) and 'model' in (item.get('id'), item.get('category'))), {})

    def _resolve_requested_model(self, requested, offered):
        if requested in offered:
            return requested
        alias = self._MODEL_ALIAS_FALLBACKS.get(requested)
        if alias and alias in offered:
            return alias
        return requested

    def _select_requested_model(self, session, request, requested):
        if not requested:
            return
        option = self._model_option(session)
        offered = {item.get('value') for item in option.get('options', [])
                   if isinstance(item, dict) and not self.model_entry_disabled(item)}
        target = self._resolve_requested_model(requested, offered)
        if target not in offered:
            raise RuntimeError(f'Vibe does not offer {requested!r} in this session. Check your Vibe model configuration.')
        if option.get('currentValue') != target:
            selection = request('session/set_config_option', {
                'sessionId': session['sessionId'], 'configId': option.get('id') or 'model', 'value': target,
            })
            if self._model_option(selection).get('currentValue') != target:
                raise RuntimeError(f'Vibe did not confirm model {requested!r}')


_STREAM = ContextVar('mistral_vibe_acp_stream', default=None)
_native = _load_sibling('native_provider')
_client = _native.client_class(VibeTransport, _STREAM, _load_sibling('live_stream'), _load_sibling('warm_session'))


def _fetch_live_vibe_catalog(force_refresh: bool = False) -> list[str] | None:
    del force_refresh
    try:
        models = [m for m in (VibeTransport().list_models(timeout_seconds=15.0) or ()) if m]
    except Exception as exc:
        log.debug('Vibe ACP dynamic catalog probe failed: %s', exc)
        return None
    return models or None


_VIBE_THINKING_SETTING_CHOICES = frozenset({'off', 'low', 'medium', 'high', 'max', 'follow_hermes'})
_VIBE_OFF_EFFORTS = frozenset({'none', 'off', 'false', 'disabled'})


def _normalize_vibe_thinking_value(raw) -> str | None:
    if raw is False:
        return 'off'
    if not isinstance(raw, str):
        return None
    norm = raw.strip().lower()
    if not norm:
        return None
    if norm in _VIBE_OFF_EFFORTS:
        return 'off'
    if norm == 'minimal':
        return 'low'
    if norm in {'xhigh', 'ultra'}:
        return 'max'
    if norm in _VIBE_THINKING_SETTING_CHOICES:
        return norm
    return None


def _read_hermes_config_readonly() -> dict:
    try:
        from hermes_cli.config import load_config_readonly
        cfg = load_config_readonly()
        return cfg if isinstance(cfg, dict) else {}
    except Exception:
        return {}


def _configured_vibe_thinking(cfg: dict | None = None) -> str:
    env_raw = os.getenv('HERMES_MISTRAL_VIBE_THINKING', '')
    if env_raw.strip():
        parsed = _normalize_vibe_thinking_value(env_raw)
        if parsed is not None:
            return parsed
    cfg = cfg if isinstance(cfg, dict) else _read_hermes_config_readonly()
    entries = ((cfg.get('plugins') or {}).get('entries') or {})
    for plugin_key in ('mistral-vibe-acp', 'mistral-acp'):
        entry = entries.get(plugin_key)
        if not isinstance(entry, dict):
            continue
        for subtree_name in ('settings', 'config'):
            subtree = entry.get(subtree_name)
            if isinstance(subtree, dict) and 'thinking' in subtree:
                parsed = _normalize_vibe_thinking_value(subtree.get('thinking'))
                if parsed is not None:
                    return parsed
    return 'off'


def _reasoning_config_to_wire_effort(reasoning_config: dict | None, *, default_setting: str = 'off') -> str:
    if isinstance(reasoning_config, dict):
        if reasoning_config.get('enabled') is False:
            return 'none'
        effort = str(reasoning_config.get('effort') or '').strip().lower()
        if effort in _VIBE_OFF_EFFORTS:
            return 'none'
        if effort == 'minimal':
            return 'low'
        if effort in {'xhigh', 'ultra'}:
            return 'max'
        if effort:
            return effort
    return 'none' if default_setting == 'off' else default_setting


class MistralACPProfile(ProviderProfile):
    def create_client(self, **kwargs):
        # Always use this package's scoped launcher, not an inherited launcher
        # path or argv from a prior plugin revision or CLI installation.
        for key in ('command', 'args', 'acp_command', 'acp_args', 'cwd'):
            kwargs.pop(key, None)
        return _client(**kwargs)

    def discover_models(self, **kwargs):
        del kwargs
        models = _fetch_live_vibe_catalog(True)
        if not models:
            return None
        return [{'id': m, 'label': m} for m in models]

    def default_reasoning_config(self, model: str | None = None) -> dict | None:
        del model
        setting = _configured_vibe_thinking()
        if setting == 'follow_hermes':
            return None
        if setting == 'off':
            return {'enabled': False}
        return {'enabled': True, 'effort': setting}

    def build_api_kwargs_extras(
        self, *, reasoning_config: dict | None = None, model: str | None = None, **context
    ) -> tuple[dict, dict]:
        """Map Hermes' resolved reasoning into a Vibe wire effort.

        Precedence: ``follow_hermes`` delegates wholly; otherwise an explicit
        Hermes choice (a per-model override, or a config that differs from
        ``agent.reasoning_effort``) wins over this plugin's own ``thinking``
        setting.

        Known limit: Hermes hands over only the resolved dict, not whether it
        came from ``--reasoning`` or from the global default, so
        ``--reasoning high`` while ``agent.reasoning_effort`` is already
        ``high`` is indistinguishable from "inherit". That case falls back to
        the plugin setting; pin ``thinking: high`` or a
        ``reasoning_overrides`` entry to make it explicit.
        """
        del context
        cfg = _read_hermes_config_readonly()
        plugin_setting = _configured_vibe_thinking(cfg)
        if plugin_setting == 'follow_hermes':
            return {}, {'reasoning_effort': _reasoning_config_to_wire_effort(reasoning_config, default_setting='off')}

        use_caller_config = False
        inherited_from_global = False
        if isinstance(reasoning_config, dict):
            has_per_model_override = False
            global_cfg = None
            try:
                from hermes_constants import parse_reasoning_effort, resolve_per_model_reasoning_effort
                agent_cfg = cfg.get('agent') if isinstance(cfg.get('agent'), dict) else {}
                has_per_model_override = (
                    resolve_per_model_reasoning_effort(model or '', agent_cfg.get('reasoning_overrides') or {})
                    is not None
                )
                global_cfg = parse_reasoning_effort(agent_cfg.get('reasoning_effort', ''))
            except Exception:
                pass
            if has_per_model_override or reasoning_config != global_cfg:
                use_caller_config = True
            else:
                inherited_from_global = True

        if inherited_from_global and plugin_setting != 'follow_hermes':
            requested = _reasoning_config_to_wire_effort(reasoning_config, default_setting=plugin_setting)
            fallback = 'none' if plugin_setting == 'off' else plugin_setting
            if requested != fallback:
                log.warning(
                    'mistral-vibe-acp: the resolved reasoning config matches agent.reasoning_effort, so '
                    'an equal --reasoning value cannot be told apart from the inherited default; using '
                    'plugin setting %r instead of %r. Set plugins.entries.mistral-vibe-acp.settings.thinking '
                    'or a reasoning_overrides entry for this model to force a level.',
                    plugin_setting, requested,
                )

        wire_effort = (
            _reasoning_config_to_wire_effort(reasoning_config, default_setting=plugin_setting)
            if use_caller_config
            else ('none' if plugin_setting == 'off' else plugin_setting)
        )
        return {}, {'reasoning_effort': wire_effort}


register_provider(MistralACPProfile(
    name='mistral-vibe-acp',
    aliases=('mistral-acp', 'vibe-acp', 'mistral-acp-native'),
    api_mode='chat_completions',
    display_name='Mistral Vibe (ACP)',
    description='Local Vibe ACP with structured Hermes-owned tools and live streaming',
    signup_url='https://console.mistral.ai/',
    env_vars=(),
    base_url=_client.marker_base_url,
    auth_type='external_process',
    process_command=_stable_launcher_command(),
    process_args=_client.default_args,
    login_args=('--setup',),
    supports_health_check=False,
    supports_vision=False,
    supports_streaming=True,
    picker_catalog=_fetch_live_vibe_catalog,
    catalog_credential_files=('~/.vibe/config.toml', '~/.vibe/whoami_cache.json', '~/.vibe/.env'),
    fallback_models=('mistral-large-4-0', 'zai-glm-5-3', 'zai-glm-5-3-flash', 'deepseek-v4-1-flash-1017', 'mistral-medium-latest'),
    model_aliases={'large': 'mistral-large-4-0', 'mistral-large-4': 'mistral-large-4-0',
                   'medium': 'mistral-medium-latest', 'glm': 'zai-glm-5-3',
                   'glm-flash': 'zai-glm-5-3-flash', 'deepseek': 'deepseek-v4-1-flash-1017',
                   'ds': 'deepseek-v4-1-flash-1017'},
))
