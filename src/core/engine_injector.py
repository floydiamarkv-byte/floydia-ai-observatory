"""
src/core/engine_injector.py — Módulo Unificado de Inyección Dinámica y Saneamiento de Motores.
Reescribe y sincroniza configuraciones con escrituras atómicas transaccionales,
backups rotativos .bak y validación sintáctica (Fix V-05, V-18, V-19) para:
- OpenCode Desktop & CLI (~/.config/opencode/opencode.jsonc)
- Hermes Desktop & CLI (~/.hermes/config.yaml + purga de caché)
- DeepSeek Harness DSH (~/.dsh/settings.yaml)
- Sincronización multi-nodo hacia HP45 vía Rsync resiliente.
"""

import os
import json
import time
import shutil
import tempfile
import subprocess
from typing import Dict, Any, List, Tuple, Optional, Callable, cast
from pathlib import Path
from config.settings import (
    BASE_DIR, GOOGLE_OPENAI_BASE, DEEPSEEK_API_BASE,
    OPENROUTER_API_BASE, NVIDIA_API_BASE, DASHSCOPE_API_BASE,
    MISTRAL_API_BASE, GROQ_API_BASE, Z_AI_API_BASE,
    ZEN_API_BASE, GROKIFIED_API_BASE, GITHUB_MODELS_BASE,
    FIREWORKS_API_BASE
)

def _resolve_workspace() -> Path:
    """Workspace del operador: $FLOYDIA_WORKSPACE o busqueda ascendente.

    Nunca una ruta absoluta hardcodeada de un usuario concreto.
    """
    env_ws = os.environ.get("FLOYDIA_WORKSPACE", "").strip()
    if env_ws:
        return Path(env_ws)
    cur = Path(__file__).resolve().parent.parent.parent
    for _ in range(6):
        if (cur / "SCRIPTS").is_dir() or (cur / ".env").exists():
            return cur
        if cur.parent == cur:
            break
        cur = cur.parent
    return Path(__file__).resolve().parent.parent.parent


WORKSPACE = _resolve_workspace()
OPENCODE_CONFIG = Path(os.path.expanduser("~/.config/opencode/opencode.jsonc"))
HERMES_CONFIG = Path(os.path.expanduser("~/.hermes/config.yaml"))
HERMES_CACHE = Path(os.path.expanduser("~/.hermes/provider_models_cache.json"))
# DSH consume la copia importada vigente; `settings.yaml` es solo un artefacto
# histórico y no debe recibir proyecciones del Observatorio.
DSH_CONFIG_USER = Path(os.path.expanduser("~/.dsh/settings.yaml.imported"))
DSH_CONFIG_WORKSPACE = WORKSPACE / "SCRIPTS" / "dsh-settings.yaml"
SYNC_HP45_SCRIPT = WORKSPACE / "SCRIPTS" / "sync_models_hp45.sh"

WRITE_GUARD_MESSAGE = (
    "⛔ Observatory config write blocked by SSOT governance. "
    "Use SCRIPTS/agent_gear.py or SCRIPTS/sync_models_all.sh for explicit, audited projections."
)


class SecurityError(Exception):
    """Destino de escritura inseguro (p.ej. symlink)."""
    pass


def _validate_json(text: str) -> None:
    """Valida que el contenido sea JSON sintácticamente correcto antes de escribir."""
    json.loads(text)


def _validate_yaml(text: str) -> None:
    """Valida que el contenido sea YAML sintácticamente correcto antes de escribir."""
    try:
        import yaml
        yaml.safe_load(text)
    except ImportError:
        pass


def _deep_merge_mapping(base: Dict[str, Any], updates: Dict[str, Any]) -> Dict[str, Any]:
    """Merge recursivo no destructivo: conserva claves desconocidas del original."""
    result = dict(base)
    for key, value in updates.items():
        current = result.get(key)
        if isinstance(current, dict) and isinstance(value, dict):
            result[key] = _deep_merge_mapping(current, value)
        else:
            result[key] = value
    return result


def _merge_model_lists(existing: Any, incoming: Any) -> List[Any]:
    """Fusiona listas de modelos DSH por `id`, sin perder modelos existentes."""
    result: List[Any] = []
    index: Dict[str, int] = {}
    for item in existing if isinstance(existing, list) else []:
        result.append(dict(item) if isinstance(item, dict) else item)
        if isinstance(item, dict) and item.get("id"):
            index[str(item["id"])] = len(result) - 1
    for item in incoming if isinstance(incoming, list) else []:
        item_id = str(item.get("id")) if isinstance(item, dict) and item.get("id") else None
        if item_id and item_id in index:
            # El modelo ya existente es identidad viva: se conserva sin sobrescribir.
            continue
        result.append(dict(item) if isinstance(item, dict) else item)
        if item_id:
            index[item_id] = len(result) - 1
    return result


def _merge_string_lists(existing: Any, incoming: Any) -> List[Any]:
    """Fusiona listas de identificadores sin duplicados y preserva el orden."""
    result: List[Any] = []
    for item in list(existing) if isinstance(existing, list) else []:
        if item not in result:
            result.append(item)
    for item in list(incoming) if isinstance(incoming, list) else []:
        if item not in result:
            result.append(item)
    return result


def _merge_opencode_provider_catalog(
    current: Dict[str, Any], updates: Dict[str, Any]
) -> Dict[str, Any]:
    """Añade modelos nuevos sin tocar metadata ni modelos ya configurados."""
    result = dict(current)
    for provider_id, new_entry in updates.items():
        current_entry = result.get(provider_id)
        if not isinstance(current_entry, dict):
            result[provider_id] = new_entry
            continue
        merged_entry = dict(current_entry)
        current_models = current_entry.get("models")
        new_models = new_entry.get("models")
        merged_models = dict(current_models) if isinstance(current_models, dict) else {}
        if isinstance(new_models, dict):
            for model_id, model_entry in new_models.items():
                merged_models.setdefault(model_id, model_entry)
        merged_entry["models"] = merged_models
        result[provider_id] = merged_entry
    return result


def _merge_hermes_provider_catalog(
    current: Dict[str, Any], updates: Dict[str, Any]
) -> Dict[str, Any]:
    """Añade modelos a providers Hermes sin reemplazar metadata existente."""
    result = dict(current)
    for provider_id, new_entry in updates.items():
        current_entry = result.get(provider_id)
        if not isinstance(current_entry, dict):
            result[provider_id] = new_entry
            continue
        merged_entry = dict(current_entry)
        merged_entry["models"] = _merge_string_lists(
            current_entry.get("models", []),
            new_entry.get("models", []),
        )
        result[provider_id] = merged_entry
    return result


def _load_json_object(path: Path) -> Dict[str, Any]:
    """Carga un objeto JSON; falla cerrado si el documento está corrupto."""
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"La raíz JSON de {path} debe ser un objeto")
    return data


def _load_yaml_object(path: Path) -> Dict[str, Any]:
    """Carga un objeto YAML; falla cerrado si el documento está corrupto."""
    import yaml
    if not path.exists():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f"La raíz YAML de {path} debe ser un objeto")
    return data


def atomic_write(
    path: Path,
    content: str,
    mode: int = 0o600,
    validator: Optional[Callable[[str], None]] = None,
    keep_backups: int = 3,
) -> Path:
    """
    Escritura transaccional y atómica de configuraciones críticas:
      1. Rechaza symlinks (anti-clobber / anti-escalada).
      2. Crea backup rotativo .<timestamp>.bak antes de modificar.
      3. Valida la sintaxis del contenido ANTES de tocar el destino.
      4. Escribe a archivo temporal en el MISMO directorio + fsync.
      5. os.replace() atómico (POSIX) + chmod 600.
    """
    path = Path(path)

    if path.is_symlink():
        raise SecurityError(f"Destino es un symlink; abortando por seguridad: {path}")

    path.parent.mkdir(parents=True, exist_ok=True)

    if path.exists():
        bak = path.with_name(f"{path.name}.{time.strftime('%Y%m%d-%H%M%S')}.bak")
        try:
            shutil.copy2(path, bak)
            backups = sorted(path.parent.glob(f"{path.name}.*.bak"))
            for old in backups[:-keep_backups]:
                old.unlink(missing_ok=True)
        except Exception as e:
            raise RuntimeError(
                f"No se pudo crear/rotar backup de {path}; escritura abortada: {e}"
            ) from e

    if validator:
        validator(content)

    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp_")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, str(path))
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return path


# Mapeo de proveedores base con metadatos para OpenCode, Hermes y DSH
PROVIDER_METADATA = {
    "google": {
        "npm": "@ai-sdk/google",
        "name": "Google AI Studio Pro",
        "env_key": "C1_GOOGLE_AISTUDIO",
        "base_url": GOOGLE_OPENAI_BASE,
        "dsh_api": "openai-completions"
    },
    "deepseek": {
        "npm": "@ai-sdk/openai",
        "name": "DeepSeek Direct",
        "env_key": "C7_DEEPSEEK",
        "base_url": f"{DEEPSEEK_API_BASE.rstrip('/')}/v1",
        "dsh_api": "openai-completions"
    },
    "openrouter": {
        "npm": "@ai-sdk/openai",
        "name": "OpenRouter Fleet",
        "env_key": "C7_OPENROUTER_OPENCODE_HP15",
        "base_url": OPENROUTER_API_BASE,
        "dsh_api": "openai-completions"
    },
    "nvidia": {
        "npm": "@ai-sdk/openai",
        "name": "NVIDIA NIM",
        "env_key": "C1_NVIDIA",
        "base_url": NVIDIA_API_BASE,
        "dsh_api": "openai-completions"
    },
    "dashscope": {
        "npm": "@ai-sdk/openai",
        "name": "Alibaba DashScope (Qwen)",
        "env_key": "C7_DASHSCOPE_API_KEY",
        "base_url": DASHSCOPE_API_BASE,
        "dsh_api": "openai-completions"
    },
    "mistral": {
        "npm": "@ai-sdk/mistral",
        "name": "Mistral AI Pro",
        "env_key": "C1_MISTRAL",
        "base_url": MISTRAL_API_BASE,
        "dsh_api": "openai-completions"
    },
    "groq": {
        "npm": "@ai-sdk/openai",
        "name": "Groq LPU",
        "env_key": "C1_GROQ",
        "base_url": GROQ_API_BASE,
        "dsh_api": "openai-completions"
    },
    "z_ai": {
        "npm": "@ai-sdk/openai",
        "name": "Z.AI (Zhipu GLM)",
        "env_key": "C1_Z_AI",
        "base_url": Z_AI_API_BASE,
        "dsh_api": "openai-completions"
    },
    "zenmux": {
        "npm": "@ai-sdk/openai",
        "name": "ZenMux Gateway",
        "env_key": "C1_ZEN_OPENCODE",
        "base_url": ZEN_API_BASE,
        "dsh_api": "openai-completions"
    },
    "grokified": {
        "npm": "@ai-sdk/openai",
        "name": "Grokified (xAI)",
        "env_key": "GROKIFIED_API_KEY",
        "base_url": GROKIFIED_API_BASE,
        "dsh_api": "openai-completions"
    },
    "github": {
        "npm": "@ai-sdk/openai",
        "name": "GitHub Models",
        "env_key": "S02_GITHUB_TOKEN_ANTIGRAVITY",
        "base_url": GITHUB_MODELS_BASE,
        "dsh_api": "openai-completions"
    },
    "fireworks": {
        "npm": "@ai-sdk/openai",
        "name": "Fireworks AI",
        "env_key": "C7_FIREWORKS_API_KEY",
        "base_url": FIREWORKS_API_BASE,
        "dsh_api": "openai-completions"
    }
}


def _resolve_default_model(models_by_provider: Dict[str, List[Dict[str, Any]]]) -> Tuple[str, str, str, str]:
    """
    Selecciona el mejor modelo principal y modelo ligero (small) disponible en la flota activa.
    Retorna: (primary_full, small_full, primary_provider, primary_model_id)
    """
    # Prioridad para modelo principal
    primary_candidates = [
        ("google", "gemini-2.5-flash"),
        ("google", "gemini-2.0-flash"),
        ("deepseek", "deepseek-chat"),
        ("openrouter", "deepseek/deepseek-chat"),
        ("openrouter", "google/gemini-2.5-flash"),
        ("openrouter", "qwen/qwen-2.5-coder-32b-instruct:free"),
        ("dashscope", "qwen3.8-max"),
        ("mistral", "codestral-latest")
    ]
    
    # Prioridad para modelo secundario (small / ultra-rápido)
    small_candidates = [
        ("groq", "llama-3.1-8b-instant"),
        ("openrouter", "nvidia/nemotron-3.5-lightning:free"),
        ("google", "gemini-2.0-flash"),
        ("dashscope", "qwen3.8-flash"),
        ("mistral", "ministral-8b-latest"),
        ("z_ai", "glm-4-flash")
    ]

    selected_primary = None
    selected_small = None

    for prov, m_id in primary_candidates:
        if prov in models_by_provider:
            for item in models_by_provider[prov]:
                if item["model_id"] == m_id:
                    selected_primary = (prov, m_id)
                    break
        if selected_primary:
            break

    for prov, m_id in small_candidates:
        if prov in models_by_provider:
            for item in models_by_provider[prov]:
                if item["model_id"] == m_id:
                    selected_small = (prov, m_id)
                    break
        if selected_small:
            break

    # Fallback si ninguno de los candidatos prioritarios está activo
    if not selected_primary and models_by_provider:
        first_prov = next(iter(models_by_provider))
        first_model = models_by_provider[first_prov][0]["model_id"]
        selected_primary = (first_prov, first_model)

    if not selected_small and models_by_provider:
        selected_small = selected_primary

    p_prov, p_mid = selected_primary if selected_primary else ("google", "gemini-2.5-flash")
    s_prov, s_mid = selected_small if selected_small else ("openrouter", "nvidia/nemotron-3.5-lightning:free")

    return f"{p_prov}/{p_mid}", f"{s_prov}/{s_mid}", p_prov, p_mid


def apply_engine_configurations(
    selected_models: Optional[List[Dict[str, Any]]] = None,
    *,
    switch_primary: bool = False,
    allow_write: bool = False,
) -> List[Tuple[str, str]]:
    """
    Proyecta catálogos de OpenCode, Hermes y DSH con escrituras atómicas y merge
    no destructivo. La escritura está cerrada por defecto (`allow_write=False`).

    `switch_primary=False` nunca cambia el modelo/provider primario de ninguna
    superficie. `switch_primary=True` solo puede invocarse desde una ruta humana
    explícita y auditada; el SSOT de motores sigue siendo agent_gear.py.
    """
    if not allow_write:
        return [(WRITE_GUARD_MESSAGE, "WARN")]

    logs = []

    # Si no se pasan modelos explícitos, recuperar del escaneo profundo o catálogo DB
    if selected_models is None:
        try:
            from src.probers.deep_probe_scanner import get_latest_deep_scan_results
            latest = get_latest_deep_scan_results()
            selected_models = [m for m in latest if m.get("is_functional") or m.get("classification") == "RESPUESTA_OK"]
        except Exception:
            selected_models = []

    # Si aún está vacío, usar un conjunto curado seguro de respaldo
    if not selected_models:
        selected_models = [
            {"provider_id": "google", "model_id": "gemini-2.5-flash", "canonical_name": "[1M•Free] Gemini 2.5 Flash", "context_window": 1048576, "is_free_tier": True},
            {"provider_id": "deepseek", "model_id": "deepseek-chat", "canonical_name": "[128k•Paid] DeepSeek Chat V3", "context_window": 131072, "is_free_tier": False},
            {"provider_id": "openrouter", "model_id": "qwen/qwen-2.5-coder-32b-instruct:free", "canonical_name": "[128k•Free] Qwen 2.5 Coder 32B", "context_window": 131072, "is_free_tier": True},
            {"provider_id": "openrouter", "model_id": "nvidia/nemotron-3.5-lightning:free", "canonical_name": "[262k•Free] Nemotron 3.5 Lightning", "context_window": 262144, "is_free_tier": True},
            {"provider_id": "groq", "model_id": "llama-3.3-70b-versatile", "canonical_name": "[128k•Free] Llama 3.3 70B", "context_window": 131072, "is_free_tier": True},
            {"provider_id": "groq", "model_id": "llama-3.1-8b-instant", "canonical_name": "[128k•Free] Llama 3.1 8B Instant", "context_window": 131072, "is_free_tier": True}
        ]

    # Agrupar modelos por provider_id
    models_by_prov: Dict[str, List[Dict[str, Any]]] = {}
    for m in selected_models:
        p_id = m.get("provider_id") or "openrouter"
        p_id = p_id.lower().replace("-", "_").split(" ")[0].split("[")[0]
        if p_id not in models_by_prov:
            models_by_prov[p_id] = []
        
        # Evitar duplicados por model_id dentro del mismo proveedor
        if not any(x["model_id"] == m["model_id"] for x in models_by_prov[p_id]):
            models_by_prov[p_id].append(m)

    primary_full, small_full, prim_prov, prim_mid = _resolve_default_model(models_by_prov)

    # ──────────────────────────────────────────────────────────────────────────
    # 1. OpenCode (~/.config/opencode/opencode.jsonc)
    # ──────────────────────────────────────────────────────────────────────────
    opencode_providers = {}
    for p_id, m_list in models_by_prov.items():
        meta = PROVIDER_METADATA.get(p_id)
        if not meta:
            continue

        prov_models = {}
        for m in m_list:
            mid = m["model_id"]
            cname = m.get("canonical_name") or mid
            ctx = m.get("context_window", 128000)
            ctx_str = f"{int(ctx/1000)}k" if ctx < 1000000 else "1M"
            cost_tag = "Free" if m.get("is_free_tier") else "Paid"
            disp_name = f"[{ctx_str}•{cost_tag}] {cname}" if "[" not in cname else cname
            prov_models[mid] = {"name": disp_name}

        if p_id == "google":
            opencode_providers[p_id] = {
                "npm": "@ai-sdk/google",
                "name": meta["name"],
                "options": {"apiKey": f"{{env:{meta['env_key']}}}"},
                "models": prov_models
            }
        else:
            opencode_providers[p_id] = {
                "npm": "@ai-sdk/openai",
                "name": meta["name"],
                "options": {
                    "baseURL": meta["base_url"],
                    "apiKey": f"{{env:{meta['env_key']}}}"
                },
                "models": prov_models
            }

    try:
        opencode_cfg = _load_json_object(OPENCODE_CONFIG)
        raw_opencode_providers = opencode_cfg.get("provider")
        current_providers: Dict[str, Any] = (
            cast(Dict[str, Any], raw_opencode_providers)
            if isinstance(raw_opencode_providers, dict)
            else {}
        )
        opencode_cfg["provider"] = _merge_opencode_provider_catalog(
            current_providers, opencode_providers
        )
        opencode_cfg.setdefault("$schema", "https://opencode.ai/config.json")
        if switch_primary:
            opencode_cfg["model"] = primary_full
            opencode_cfg["small_model"] = small_full

        content_json = json.dumps(opencode_cfg, indent=2, ensure_ascii=False)
        atomic_write(OPENCODE_CONFIG, content_json, validator=_validate_json)
        total_oc_models = sum(
            len(p.get("models", {}))
            for p in opencode_cfg["provider"].values()
            if isinstance(p, dict)
        )
        logs.append((f"✅ OpenCode fusionado ({len(opencode_providers)} proveedores touched, {total_oc_models} modelos totales): {OPENCODE_CONFIG}", "SUCCESS"))
    except Exception as e:
        logs.append((f"❌ Error configurando OpenCode: {e}", "ERROR"))

    # ──────────────────────────────────────────────────────────────────────────
    # 2. Hermes Agent CLI & Desktop (~/.hermes/config.yaml & cache)
    #    Esquema v0.23.x: `key_env` + `api_mode`. NUNCA `env_key` ni `api:`:
    #    Hermes interpreta `api` como dirección de endpoint (ENDPOINT_ADDRESS_FIELDS)
    #    y dejaría base_url="openai-completions" -> UnsupportedProtocol. Escritura
    #    no destructiva: preserva fallback_providers, stt, _config_version, gateway…
    # ──────────────────────────────────────────────────────────────────────────
    hermes_cache_providers = {}
    new_hermes_providers: Dict[str, Dict[str, Any]] = {}

    for p_id, m_list in models_by_prov.items():
        meta = PROVIDER_METADATA.get(p_id)
        if not meta:
            continue

        model_ids = [m["model_id"] for m in m_list]
        hermes_cache_providers[p_id] = {
            "name": meta["name"],
            "models": model_ids,
            "base_url": meta["base_url"]
        }
        entry: Dict[str, Any] = {
            "name": meta["name"],
            "key_env": meta["env_key"],
            "base_url": meta["base_url"],
            "api_mode": "chat_completions",
            "models": model_ids,
        }
        # Endpoint loopback (proxy NIM local): no exige credencial real.
        if "127.0.0.1" in meta["base_url"] or "localhost" in meta["base_url"]:
            entry["api_key"] = "local"
        new_hermes_providers[p_id] = entry

    prim_meta = PROVIDER_METADATA.get(prim_prov, PROVIDER_METADATA["google"])
    prim_base_url = prim_meta["base_url"]

    try:
        import yaml  # PyYAML (ya lo usa el validador)
        cfg = _load_yaml_object(HERMES_CONFIG)
        raw_prev_model = cfg.get("model")
        prev_model: Dict[str, Any] = (
            cast(Dict[str, Any], raw_prev_model) if isinstance(raw_prev_model, dict) else {}
        )
        raw_providers = cfg.get("providers")
        provs: Dict[str, Any] = (
            cast(Dict[str, Any], raw_providers) if isinstance(raw_providers, dict) else {}
        )

        provs = _merge_hermes_provider_catalog(provs, new_hermes_providers)

        # Sanea entradas legacy que aún traigan `env_key` o un `api` no-URL.
        for _e in provs.values():
            if not isinstance(_e, dict):
                continue
            if "env_key" in _e and "key_env" not in _e:
                _e["key_env"] = _e.pop("env_key")
            _api = _e.get("api")
            if isinstance(_api, str) and not _api.startswith(("http://", "https://", "{")):
                _e.setdefault("api_mode", "chat_completions")
                _e.pop("api", None)
        cfg["providers"] = provs

        model_block: Dict[str, Any] = {
            "default": prim_mid,
            "provider": prim_prov,
            "base_url": prim_base_url,
        }
        # Conserva context_length solo si el modelo no cambió (evita tallas obsoletas).
        if (prev_model.get("provider") == prim_prov
                and prev_model.get("default") == prim_mid
                and prev_model.get("context_length")):
            model_block["context_length"] = prev_model["context_length"]
        # El primario solo cambia con una petición humana explícita.
        if switch_primary:
            cfg["model"] = model_block

        hermes_yaml_content = yaml.safe_dump(
            cfg, sort_keys=False, allow_unicode=True, default_flow_style=False
        )
    except ImportError:
        # Sin PyYAML no se puede fusionar con seguridad: NO se toca el harness vivo.
        hermes_yaml_content = None
        logs.append((
            "⚠️ PyYAML ausente: no se reescribe ~/.hermes/config.yaml "
            "(se evita corromper el harness).", "WARN"))
    except Exception as e:
        hermes_yaml_content = None
        logs.append((f"❌ Error cargando/fusionando Hermes; no se escribe: {e}", "ERROR"))

    try:
        if hermes_yaml_content is not None:
            atomic_write(HERMES_CONFIG, hermes_yaml_content, validator=_validate_yaml)
            # Fusionar también la caché de modelos, sin borrar proveedores previos.
            cache_cfg = _load_json_object(HERMES_CACHE)
            raw_cache_providers = cache_cfg.get("providers")
            cache_providers: Dict[str, Any] = (
                cast(Dict[str, Any], raw_cache_providers)
                if isinstance(raw_cache_providers, dict)
                else {}
            )
            cache_content = json.dumps({
                "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "providers": _merge_hermes_provider_catalog(
                    cache_providers, hermes_cache_providers
                )
            }, indent=2)
            atomic_write(HERMES_CACHE, cache_content, validator=_validate_json)
            logs.append((f"✅ Hermes Agent fusionado ({len(new_hermes_providers)} proveedores tocados): {HERMES_CONFIG}", "SUCCESS"))
    except Exception as e:
        logs.append((f"❌ Error configurando Hermes: {e}", "ERROR"))

    # ──────────────────────────────────────────────────────────────────────────
    # 3. DeepSeek Harness DSH (schema vigente: llm-pi-ai.providers)
    # ──────────────────────────────────────────────────────────────────────────
    dsh_provider_entries: Dict[str, Dict[str, Any]] = {}
    for p_id, m_list in models_by_prov.items():
        meta = PROVIDER_METADATA.get(p_id)
        if not meta:
            continue
        model_entries = []
        for m in m_list:
            model_entries.append({
                "id": m["model_id"],
                "name": m.get("canonical_name") or m["model_id"],
                "contextWindow": m.get("context_window", 131072),
            })
        dsh_provider_entries[p_id] = {
            "api": meta["dsh_api"],
            "displayName": meta["name"],
            "apiKeyEnv": meta["env_key"],
            "baseURL": meta["base_url"],
            "models": model_entries,
        }

    try:
        import yaml
        rendered_targets: List[Tuple[Path, str]] = []
        targets = list(dict.fromkeys([DSH_CONFIG_USER, DSH_CONFIG_WORKSPACE]))
        for target in targets:
            cfg = _load_yaml_object(target)
            raw_llm_block = cfg.get("llm-pi-ai")
            llm_block: Dict[str, Any] = (
                cast(Dict[str, Any], raw_llm_block)
                if isinstance(raw_llm_block, dict)
                else {}
            )
            raw_providers = llm_block.get("providers")
            providers: Dict[str, Any] = (
                cast(Dict[str, Any], raw_providers)
                if isinstance(raw_providers, dict)
                else {}
            )

            for p_id, new_entry in dsh_provider_entries.items():
                current_entry = providers.get(p_id)
                if isinstance(current_entry, dict):
                    merged_entry = dict(current_entry)
                    existing_models = current_entry.get("models", [])
                else:
                    merged_entry = dict(new_entry)
                    existing_models = []
                merged_entry["models"] = _merge_model_lists(
                    existing_models,
                    new_entry.get("models", []),
                )
                providers[p_id] = merged_entry

            llm_block["providers"] = providers
            cfg["llm-pi-ai"] = llm_block
            cfg.setdefault("version", 2)
            if switch_primary:
                cfg["default_provider"] = prim_prov
                cfg["default_model"] = prim_mid
                agent_default = cfg.get("agent-default-model")
                if not isinstance(agent_default, dict):
                    agent_default = {}
                agent_default["provider"] = prim_prov
                agent_default["model"] = prim_mid
                cfg["agent-default-model"] = agent_default

            content = yaml.safe_dump(
                cfg, sort_keys=False, allow_unicode=True, default_flow_style=False
            )
            _validate_yaml(content)
            rendered_targets.append((target, content))

        for target, content in rendered_targets:
            atomic_write(target, content, validator=_validate_yaml)
        logs.append((f"✅ DeepSeek Harness fusionado ({len(dsh_provider_entries)} proveedores tocados, {len(rendered_targets)} superficies): {DSH_CONFIG_USER}", "SUCCESS"))
    except ImportError:
        logs.append(("⚠️ PyYAML ausente: no se reescribe DSH.", "WARN"))
    except Exception as e:
        logs.append((f"❌ Error configurando DSH; no se escribe: {e}", "ERROR"))

    return logs


def sync_to_hp45(*, allow_write: bool = False) -> Tuple[str, str]:
    """Sincroniza HP45 solo desde una ruta humana explícita y auditada."""
    if not allow_write:
        return (WRITE_GUARD_MESSAGE, "WARN")
    if not SYNC_HP45_SCRIPT.exists():
        return (f"⚠️ Script de sincronización no encontrado: {SYNC_HP45_SCRIPT}", "WARN")

    cmd = ["bash", str(SYNC_HP45_SCRIPT), "hp45", "tec"]
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=25,
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.environ.get("HOME", "/home/tec")}
        )
        if res.returncode == 0:
            return ("✅ Sincronización resiliente completada exitosamente hacia HP45 (192.168.1.205).", "SUCCESS")
        return (f"⚠️ Rsync finalizado con advertencias: {res.stdout.strip()[:150]}", "WARN")
    except subprocess.TimeoutExpired:
        return ("⚠️ Timeout conectando a HP45 (nodo portátil apagado o fuera de red).", "WARN")
    except Exception as e:
        return (f"❌ Error en sincronización a HP45: {e}", "ERROR")
