"""
tests/test_deep_scanner_and_injection.py — Pruebas Unitarias y de Integración.
Valida el clasificador determinista de 6 estados, la extracción de candidatos
y la reconfiguración atómica en frío de OpenCode, Hermes y DeepSeek Harness.
"""

import os
import json
import yaml
from pathlib import Path

from src.probers.deep_probe_scanner import (
    classify_response, get_candidate_scan_targets,
    STATUS_OK, STATUS_NO_BALANCE, STATUS_FREE_TIER_EXHAUSTED,
    STATUS_UNAUTHORIZED, STATUS_NO_RESPONSE, STATUS_ERROR
)
from src.core import engine_injector as injector


def test_classify_response_ok():
    """Valida que una respuesta HTTP 200 con contenido válido se clasifique como RESPUESTA_OK."""
    mock_body = json.dumps({
        "choices": [{"message": {"content": "¡Hola! Sí, estoy funcionando correctamente."}}]
    })
    cls, msg = classify_response(200, mock_body, "", 120.0)
    assert cls == STATUS_OK
    assert "🟢" in msg


def test_classify_response_no_balance():
    """Valida que un HTTP 402 o mensaje de cuota insuficiente se clasifique como SIN_SALDO."""
    cls_402, _ = classify_response(402, "Payment Required", "Payment Required", 50.0)
    assert cls_402 == STATUS_NO_BALANCE

    mock_err_body = json.dumps({"error": {"message": "You exceeded your current quota, please check your plan and billing details."}})
    cls_quota, _ = classify_response(400, mock_err_body, "insufficient_quota", 80.0)
    assert cls_quota == STATUS_NO_BALANCE


def test_classify_response_free_tier_exhausted():
    """Valida que un HTTP 429 o rate limit se clasifique como FREE_TIER_AGOTADO."""
    cls_429, _ = classify_response(429, "Too Many Requests", "Rate limit exceeded", 40.0)
    assert cls_429 == STATUS_FREE_TIER_EXHAUSTED


def test_classify_response_unauthorized():
    """Valida que un HTTP 401/403 o error de token se clasifique como NO_AUTORIZADO."""
    cls_401, _ = classify_response(401, "Unauthorized", "Invalid API key provided", 30.0)
    assert cls_401 == STATUS_UNAUTHORIZED

    cls_403, _ = classify_response(403, "Forbidden", "Permission Denied", 30.0)
    assert cls_403 == STATUS_UNAUTHORIZED


def test_classify_response_timeout_and_empty():
    """Valida que un timeout o cuerpo vacío se clasifique como SIN_RESPUESTA."""
    cls_empty, _ = classify_response(200, "", "", 0.0)
    assert cls_empty == STATUS_NO_RESPONSE

    cls_timeout, _ = classify_response(0, "", "timed out", 5000.0)
    assert cls_timeout == STATUS_NO_RESPONSE


def test_classify_response_error():
    """Valida que un HTTP 500 o 503 se clasifique como ERROR."""
    cls_500, _ = classify_response(500, "Internal Server Error", "Server Error", 200.0)
    assert cls_500 == STATUS_ERROR


def test_get_candidate_scan_targets(monkeypatch):
    """Valida que el generador de candidatos retorne una lista poblada con metadatos válidos.

    Hermetico: los candidatos se derivan de las credenciales disponibles en el
    entorno. Sin una clave inyectada la lista es vacia (y el test solo pasaba
    en la maquina del desarrollador, fallando en CI).
    """
    import src.probers.deep_probe_scanner as scanner

    monkeypatch.setattr(
        scanner, "GOOGLE_ACCOUNTS",
        [{"name": "TEST_GOOGLE_AISTUDIO", "key": "dummy-test-key"}],
    )
    targets = scanner.get_candidate_scan_targets()
    assert isinstance(targets, list)
    assert len(targets) > 0
    for t in targets:
        assert "provider_id" in t
        assert "model_id" in t
        assert "base_url" in t


MOCK_SELECTED = [
    {
        "provider_id": "google",
        "model_id": "gemini-2.5-flash",
        "canonical_name": "[1M•Free] Gemini 2.5 Flash",
        "context_window": 1048576,
        "is_free_tier": True,
    },
    {
        "provider_id": "deepseek",
        "model_id": "deepseek-chat",
        "canonical_name": "[128k•Paid] DeepSeek Chat V3",
        "context_window": 131072,
        "is_free_tier": False,
    },
    {
        "provider_id": "groq",
        "model_id": "llama-3.1-8b-instant",
        "canonical_name": "[128k•Free] Llama 3.1 8B",
        "context_window": 131072,
        "is_free_tier": True,
    },
]


def _prepare_config_fixtures(tmp_path, monkeypatch):
    """Crea superficies temporales con claves desconocidas que deben sobrevivir."""
    opencode = tmp_path / "opencode.jsonc"
    hermes = tmp_path / "hermes.yaml"
    hermes_cache = tmp_path / "hermes-cache.json"
    dsh_user = tmp_path / "settings.yaml.imported"
    dsh_workspace = tmp_path / "dsh-settings.yaml"

    opencode.write_text(json.dumps({
        "$schema": "https://opencode.ai/config.json",
        "model": "keep/primary",
        "small_model": "keep/small",
        "enabled_providers": ["keep"],
        "disabled_providers": ["blocked"],
        "agent": {"keep-agent": {"model": "keep/primary"}},
        "permission": {"edit": "allow"},
        "mcp": {"keep-mcp": {"type": "local"}},
        "provider": {
            "keep": {"models": {"old": {"name": "Old"}}, "custom": {"x": 1}},
            "google": {
                "npm": "custom-npm",
                "name": "Custom Google",
                "models": {"gemini-old": {"name": "Old Gemini"}},
                "custom": {"keep": True},
                "options": {"apiKey": "custom-key", "timeout": 120000},
            },
        },
    }), encoding="utf-8")

    hermes_doc = {
        "model": {"default": "keep-model", "provider": "keep", "base_url": "http://keep"},
        "providers": {
            "keep": {"models": ["keep-model"], "custom": {"keep": True}},
            "google": {
                "name": "Custom Hermes",
                "key_env": "CUSTOM_KEY",
                "base_url": "http://custom-hermes",
                "models": ["old-google-model"],
                "custom": {"keep": True},
            },
        },
        "gateway": {"custom": True},
        "fallback_providers": ["keep"],
    }
    hermes.write_text(yaml.safe_dump(hermes_doc, sort_keys=False), encoding="utf-8")
    hermes_cache.write_text(json.dumps({
        "updated_at": "old",
        "providers": {"keep": {"models": ["keep-model"], "custom": True}},
    }), encoding="utf-8")

    dsh_doc = {
        "version": 2,
        "default_provider": "keep",
        "default_model": "keep-model",
        "theme": "custom-theme",
        "agent-default-model": {"provider": "keep", "model": "keep-model"},
        "llm-pi-ai": {
            "custom": True,
            "providers": {
                "keep": {"custom": True, "models": [{"id": "keep-model", "name": "Keep"}]},
                "google": {
                    "api": "custom-api",
                    "displayName": "Custom DSH",
                    "baseURL": "http://custom-dsh",
                    "custom": True,
                    "models": [{"id": "old-google-model", "name": "Old Google"}],
                },
            },
        },
        "custom-top-level": {"keep": True},
    }
    dsh_content = yaml.safe_dump(dsh_doc, sort_keys=False)
    dsh_user.write_text(dsh_content, encoding="utf-8")
    dsh_workspace.write_text(dsh_content, encoding="utf-8")

    monkeypatch.setattr(injector, "OPENCODE_CONFIG", opencode)
    monkeypatch.setattr(injector, "HERMES_CONFIG", hermes)
    monkeypatch.setattr(injector, "HERMES_CACHE", hermes_cache)
    monkeypatch.setattr(injector, "DSH_CONFIG_USER", dsh_user)
    monkeypatch.setattr(injector, "DSH_CONFIG_WORKSPACE", dsh_workspace)
    return opencode, hermes, hermes_cache, dsh_user, dsh_workspace


def test_apply_engine_configurations_dynamic_preserves_identity(tmp_path, monkeypatch):
    """El merge actualiza catálogos sin borrar identidad ni cambiar primarios."""
    opencode, hermes, hermes_cache, dsh_user, dsh_workspace = _prepare_config_fixtures(
        tmp_path, monkeypatch
    )

    logs = injector.apply_engine_configurations(
        MOCK_SELECTED,
        allow_write=True,
        switch_primary=False,
    )
    assert len(logs) == 3
    assert not any(level == "ERROR" for _msg, level in logs)

    oc_data = json.loads(opencode.read_text(encoding="utf-8"))
    assert oc_data["model"] == "keep/primary"
    assert oc_data["small_model"] == "keep/small"
    assert oc_data["agent"]["keep-agent"]["model"] == "keep/primary"
    assert oc_data["permission"]["edit"] == "allow"
    assert oc_data["mcp"]["keep-mcp"]["type"] == "local"
    assert oc_data["provider"]["keep"]["custom"] == {"x": 1}
    assert oc_data["provider"]["google"]["custom"] == {"keep": True}
    assert oc_data["provider"]["google"]["npm"] == "custom-npm"
    assert oc_data["provider"]["google"]["name"] == "Custom Google"
    assert oc_data["provider"]["google"]["options"] == {
        "apiKey": "custom-key",
        "timeout": 120000,
    }
    assert "gemini-old" in oc_data["provider"]["google"]["models"]
    assert "gemini-2.5-flash" in oc_data["provider"]["google"]["models"]
    assert "deepseek" in oc_data["provider"]

    hermes_data = yaml.safe_load(hermes.read_text(encoding="utf-8"))
    assert hermes_data["model"]["default"] == "keep-model"
    assert hermes_data["model"]["provider"] == "keep"
    assert hermes_data["gateway"]["custom"] is True
    assert hermes_data["fallback_providers"] == ["keep"]
    assert hermes_data["providers"]["keep"]["custom"] == {"keep": True}
    assert hermes_data["providers"]["google"]["custom"] == {"keep": True}
    assert hermes_data["providers"]["google"]["name"] == "Custom Hermes"
    assert hermes_data["providers"]["google"]["key_env"] == "CUSTOM_KEY"
    assert hermes_data["providers"]["google"]["base_url"] == "http://custom-hermes"
    assert "old-google-model" in hermes_data["providers"]["google"]["models"]
    assert "gemini-2.5-flash" in hermes_data["providers"]["google"]["models"]

    cache_data = json.loads(hermes_cache.read_text(encoding="utf-8"))
    assert cache_data["providers"]["keep"]["custom"] is True

    for dsh_path in (dsh_user, dsh_workspace):
        dsh_data = yaml.safe_load(dsh_path.read_text(encoding="utf-8"))
        assert dsh_data["default_provider"] == "keep"
        assert dsh_data["default_model"] == "keep-model"
        assert dsh_data["agent-default-model"] == {
            "provider": "keep",
            "model": "keep-model",
        }
        assert dsh_data["theme"] == "custom-theme"
        assert dsh_data["custom-top-level"] == {"keep": True}
        providers = dsh_data["llm-pi-ai"]["providers"]
        assert providers["keep"]["custom"] is True
        assert providers["google"]["custom"] is True
        assert providers["google"]["api"] == "custom-api"
        assert providers["google"]["displayName"] == "Custom DSH"
        assert providers["google"]["baseURL"] == "http://custom-dsh"
        google_models = {model["id"]: model for model in providers["google"]["models"]}
        assert "old-google-model" in google_models
        assert "gemini-2.5-flash" in google_models
        assert "deepseek" in providers


def test_switch_primary_changes_only_explicit_primary_fields(tmp_path, monkeypatch):
    """`switch_primary=True` cambia primarios y aun así conserva claves desconocidas."""
    opencode, hermes, _cache, dsh_user, _dsh_workspace = _prepare_config_fixtures(
        tmp_path, monkeypatch
    )

    logs = injector.apply_engine_configurations(
        MOCK_SELECTED,
        allow_write=True,
        switch_primary=True,
    )
    assert not any(level == "ERROR" for _msg, level in logs)

    oc_data = json.loads(opencode.read_text(encoding="utf-8"))
    assert oc_data["model"] == "google/gemini-2.5-flash"
    assert oc_data["small_model"] == "groq/llama-3.1-8b-instant"
    assert oc_data["permission"]["edit"] == "allow"

    hermes_data = yaml.safe_load(hermes.read_text(encoding="utf-8"))
    assert hermes_data["model"]["default"] == "gemini-2.5-flash"
    assert hermes_data["model"]["provider"] == "google"
    assert hermes_data["gateway"]["custom"] is True

    dsh_data = yaml.safe_load(dsh_user.read_text(encoding="utf-8"))
    assert dsh_data["default_provider"] == "google"
    assert dsh_data["default_model"] == "gemini-2.5-flash"
    assert dsh_data["agent-default-model"]["provider"] == "google"
    assert dsh_data["agent-default-model"]["model"] == "gemini-2.5-flash"
    assert dsh_data["custom-top-level"] == {"keep": True}


def test_config_writes_are_blocked_by_default(tmp_path, monkeypatch):
    """Sin `allow_write=True` no se modifica ninguna superficie."""
    paths = _prepare_config_fixtures(tmp_path, monkeypatch)
    before = {path: path.read_bytes() for path in paths}

    logs = injector.apply_engine_configurations(MOCK_SELECTED)

    assert logs == [(injector.WRITE_GUARD_MESSAGE, "WARN")]
    assert {path: path.read_bytes() for path in paths} == before


def test_invalid_opencode_json_fails_closed(tmp_path, monkeypatch):
    """Un JSON corrupto no se sustituye por un objeto vacío."""
    opencode, _hermes, _cache, _dsh_user, _dsh_workspace = _prepare_config_fixtures(
        tmp_path, monkeypatch
    )
    opencode.write_text("{ invalid json", encoding="utf-8")
    before = opencode.read_bytes()

    logs = injector.apply_engine_configurations(MOCK_SELECTED, allow_write=True)

    assert any(level == "ERROR" and "OpenCode" in msg for msg, level in logs)
    assert opencode.read_bytes() == before


def test_hp45_sync_is_blocked_by_default(monkeypatch):
    """La sincronización HP45 queda cerrada sin autorización explícita."""
    called = False

    def _unexpected_run(*_args, **_kwargs):
        nonlocal called
        called = True
        raise AssertionError("subprocess.run no debe ejecutarse")

    monkeypatch.setattr(injector.subprocess, "run", _unexpected_run)
    message, level = injector.sync_to_hp45()

    assert level == "WARN"
    assert message == injector.WRITE_GUARD_MESSAGE
    assert called is False
