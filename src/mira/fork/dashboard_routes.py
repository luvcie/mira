"""Dashboard API for T3 Code status and runtime settings (fork feature).

Registers on the shared dashboard router; mira.dashboard.api imports this module.
"""

from __future__ import annotations

import asyncio
import json

from fastapi import HTTPException, Request
from pydantic import BaseModel

from mira.dashboard import api as _api
from mira.dashboard.api import _require_admin, router


class T3CodeSettingsUpdate(BaseModel):
    """Runtime-safe T3 Code dashboard overrides (never exposes or edits auth/endpoints)."""

    routing: dict[str, str] | None = None
    fallback_enabled: bool | None = None
    fallback_targets: list[str] | None = None
    fallback_on_usage_limit: bool | None = None
    fallback_on_error: bool | None = None
    max_concurrent_threads: int | None = None
    profile: str | None = None


@router.get("/api/settings/t3code/status")
async def get_t3code_status(
    request: Request,
    refresh: bool = False,
    search: str | None = None,
) -> dict:
    """Inspect live T3 Code connection, discovered providers/models, routing, and sessions."""
    _require_admin(request)
    from mira.config import load_config
    from mira.core.review_status import tracker as review_tracker
    from mira.dashboard.model_catalog import _cache as catalog_cache
    from mira.dashboard.models_config import _load_t3_dashboard_overrides
    from mira.llm.t3code.models import (
        T3_ROUTING_STAGES,
        format_t3code_model_spec,
    )
    from mira.llm.t3code.profiles import available_profiles
    from mira.llm.t3code.provider import (
        T3CodeProvider,
        active_thread_count,
        clear_discovery_cache,
    )

    config = load_config()
    enabled = config.llm.provider in {"t3code", "t3-code", "t3_code"}
    effective_llm, db_routing = _load_t3_dashboard_overrides(config.llm, use_dashboard=True)
    t3 = effective_llm.t3code

    connected = False
    environment_id: str | None = t3.environment_id
    runtime_ceiling: str | None = None
    interaction_ceiling: str | None = None
    error_msg: str | None = None
    providers_out: list[dict] = []

    if enabled:
        if refresh:
            clear_discovery_cache(clear_cooldowns=False)
            catalog_cache.clear()
        provider = T3CodeProvider(effective_llm)
        try:
            snap = await asyncio.wait_for(
                provider.discover_capabilities(
                    force_refresh=refresh,
                    search=search.strip() if search and search.strip() else None,
                ),
                timeout=15.0,
            )
            connected = True
            runtime_ceiling = snap.runtime_mode
            interaction_ceiling = snap.interaction_mode
            for prov in snap.providers:
                providers_out.append(
                    {
                        "id": prov.provider_instance_id,
                        "driver": prov.driver_kind,
                        "display_name": prov.display_name,
                        "available": prov.available,
                        "constraints": list(prov.constraints),
                        "runtime_modes": list(prov.supported_runtime_modes()),
                        "omitted_models": prov.omitted_models,
                        "models": [
                            {
                                "id": m.id,
                                "spec": format_t3code_model_spec(prov.provider_instance_id, m.id),
                                "label": f"{prov.display_name} · {m.display_label}",
                                "model_label": m.display_label,
                                "options": [
                                    {"id": o.id, "values": list(o.values), "default": o.default}
                                    for o in m.options
                                ],
                            }
                            for m in prov.models
                        ],
                    }
                )
        except Exception as exc:
            error_msg = getattr(exc, "safe_message", None) or str(exc)

    from mira.llm.t3code.models import T3CodeTargetRoute

    routing_out: dict[str, str] = {}
    config_routing_out: dict[str, str] = {}
    for stage in T3_ROUTING_STAGES:
        cfg_spec = t3.routing[stage].to_model_spec() or "" if stage in t3.routing else ""
        config_routing_out[stage] = cfg_spec
        db_val = db_routing.get(stage)
        if isinstance(db_val, str) and db_val.strip():
            routing_out[stage] = db_val.strip()
        elif isinstance(db_val, dict):
            try:
                routing_out[stage] = T3CodeTargetRoute.model_validate(db_val).to_model_spec() or ""
            except Exception:
                routing_out[stage] = ""
        else:
            routing_out[stage] = cfg_spec

    model_updates: dict[str, str] = {}
    if connected:
        from mira.fork.model_updates import newer_models, pinned_model_specs

        model_updates = newer_models(
            pinned_model_specs(effective_llm, routing_out),
            [m["spec"] for p in providers_out if p["available"] for m in p["models"]],
        )

    profiles_out = {
        name: {"description": prof.description, "security_only": prof.security_only}
        for name, prof in available_profiles(config.review.profiles).items()
    }

    recent_reviews = [
        {
            "repo": job.repo,
            "pr_number": job.pr_number,
            "pr_title": job.pr_title,
            "pr_url": job.pr_url,
            "status": job.status,
            "t3_sessions": job.t3_sessions,
        }
        for job in review_tracker.get_all()
        if job.t3_sessions or job.status == "reviewing"
    ]

    return {
        "enabled": enabled,
        "connected": connected,
        "endpoint": t3.endpoint,
        "environment_id": environment_id,
        "runtime_mode": t3.runtime_mode,
        "interaction_mode": t3.interaction_mode,
        "runtime_mode_ceiling": runtime_ceiling,
        "interaction_mode_ceiling": interaction_ceiling,
        "workspace_mode": t3.workspace_mode,
        "active_threads": active_thread_count(t3.endpoint),
        "max_concurrent_threads": t3.max_concurrent_threads,
        "error": error_msg,
        "providers": providers_out,
        "routing": routing_out,
        "config_routing": config_routing_out,
        "fallback": {
            "enabled": t3.fallback.enabled,
            "targets": list(t3.fallback.targets),
            "on_usage_limit": t3.fallback.on_usage_limit,
            "on_error": t3.fallback.on_error,
        },
        # Pinned model spec -> newer spec of the same line that T3 Code now offers.
        "model_updates": model_updates,
        "profile": config.review.profile or "",
        "profiles": profiles_out,
        "recent_reviews": recent_reviews,
    }


@router.put("/api/settings/t3code")
def set_t3code_settings(body: T3CodeSettingsUpdate, request: Request) -> dict:
    """Persist runtime-safe T3 Code routing, profile, fallback, and concurrency overrides."""
    _require_admin(request)
    from mira.config import load_config
    from mira.dashboard.models_config import _load_t3_dashboard_overrides
    from mira.llm.t3code.models import T3_ROUTING_STAGES, T3CodeFallbackConfig
    from mira.llm.t3code.profiles import available_profiles

    config = load_config()
    effective_llm, _existing_db_routing = _load_t3_dashboard_overrides(
        config.llm, use_dashboard=True
    )

    # Validate every field before any DB write so a 400 leaves settings untouched.
    if body.routing is not None:
        unknown = [k for k in body.routing if k not in T3_ROUTING_STAGES]
        if unknown:
            raise HTTPException(
                status_code=400,
                detail=f"Unknown routing stage(s): {', '.join(sorted(unknown))}",
            )
    if body.max_concurrent_threads is not None and not (1 <= body.max_concurrent_threads <= 20):
        raise HTTPException(
            status_code=400,
            detail="max_concurrent_threads must be between 1 and 20",
        )
    cleaned_profile = body.profile.strip().lower() if body.profile is not None else ""
    if cleaned_profile and cleaned_profile not in available_profiles(config.review.profiles):
        raise HTTPException(
            status_code=400,
            detail=f"Unknown review profile {cleaned_profile!r}",
        )

    if body.routing is not None:
        # Only persist entries that differ from YAML config defaults so saving
        # unrelated settings never freezes YAML routes (and strips their options).
        cleaned: dict[str, str] = {}
        for k, v in body.routing.items():
            val = v.strip()
            if not val:
                continue
            cfg_route = config.llm.t3code.routing.get(k)
            cfg_spec = cfg_route.to_model_spec() if cfg_route else ""
            if val != cfg_spec:
                cleaned[k] = val
        _api._app_db.set_setting("t3code_routing", json.dumps(cleaned) if cleaned else "")

    if (
        body.fallback_enabled is not None
        or body.fallback_targets is not None
        or body.fallback_on_usage_limit is not None
        or body.fallback_on_error is not None
    ):
        cur_fb = effective_llm.t3code.fallback
        fb = T3CodeFallbackConfig(
            enabled=(
                body.fallback_enabled if body.fallback_enabled is not None else cur_fb.enabled
            ),
            targets=(
                [t.strip() for t in body.fallback_targets if t.strip()]
                if body.fallback_targets is not None
                else list(cur_fb.targets)
            ),
            on_usage_limit=(
                body.fallback_on_usage_limit
                if body.fallback_on_usage_limit is not None
                else cur_fb.on_usage_limit
            ),
            on_error=(
                body.fallback_on_error if body.fallback_on_error is not None else cur_fb.on_error
            ),
        )
        _api._app_db.set_setting("t3code_fallback", fb.model_dump_json())

    if body.max_concurrent_threads is not None:
        _api._app_db.set_setting("t3code_max_concurrent_threads", str(body.max_concurrent_threads))

    if body.profile is not None:
        overrides = _api._app_db.get_global_review_overrides()
        review_overrides = dict(overrides.get("review") or {})
        if cleaned_profile:
            review_overrides["profile"] = cleaned_profile
        else:
            review_overrides.pop("profile", None)
        if review_overrides:
            overrides["review"] = review_overrides
        else:
            overrides.pop("review", None)
        _api._app_db.set_global_review_overrides(overrides)

    return {"ok": True}
