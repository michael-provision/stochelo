from collections.abc import Mapping
import math
from typing import Any

from django.apps import AppConfig
from django.conf import settings

from stochelo.async_wire import configure_async_pool
from stochelo.patch import install as install_stochelo
from stochelo.shadow import (
    disable_shadow_check,
    enable_shadow_check,
    validate_on_mismatch,
    validate_sample_rate,
)
from stochelo.telemetry import set_telemetry_hook
from stochelo.wire import (
    disable_direct_driver,
    enable_direct_driver,
    register_fork_handler,
)

_KNOWN_KEYS = frozenset(
    {
        "ENABLED",
        "DIRECT_DRIVER",
        "SHADOW_SAMPLE_RATE",
        "SHADOW_ON_MISMATCH",
        "SHADOW_RETURN_NATIVE",
        "TELEMETRY_HOOK",
        "ASYNC_POOL_MAX_SIZE",
        "ASYNC_POOL_IDLE_TIMEOUT",
        "ASYNC_POOL_MAX_LIFETIME",
        "ASYNC_POOL_ACQUIRE_TIMEOUT",
    }
)


def _validate_pool_timeout_setting(key: str, value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"STOCHELO['{key}'] must be a positive number or None, got {value!r}.")
    fval = float(value)
    if not math.isfinite(fval) or fval <= 0.0:
        raise ValueError(
            f"STOCHELO['{key}'] must be a positive finite number or None, got {value!r}."
        )
    return fval


def parse_stochelo_settings(raw_config: Any) -> dict[str, Any]:
    if raw_config is None:
        config: Mapping[str, Any] = {}
    elif isinstance(raw_config, Mapping):
        config = raw_config
    else:
        raise ValueError(
            f"settings.STOCHELO must be a mapping, got {type(raw_config).__name__}."
        )

    unknown = sorted(k for k in config if k not in _KNOWN_KEYS)
    if unknown:
        raise ValueError(f"Unknown settings.STOCHELO option(s): {', '.join(unknown)}.")

    enabled = config.get("ENABLED", True)
    if not isinstance(enabled, bool):
        raise ValueError(f"STOCHELO['ENABLED'] must be a bool, got {enabled!r}.")

    direct_driver = config.get("DIRECT_DRIVER", False)
    if not isinstance(direct_driver, bool):
        raise ValueError(
            f"STOCHELO['DIRECT_DRIVER'] must be a bool, got {direct_driver!r}."
        )

    sample_rate = validate_sample_rate(config.get("SHADOW_SAMPLE_RATE", 0.0))
    on_mismatch = validate_on_mismatch(config.get("SHADOW_ON_MISMATCH", "log"))

    return_native = config.get("SHADOW_RETURN_NATIVE", False)
    if not isinstance(return_native, bool):
        raise ValueError(
            f"STOCHELO['SHADOW_RETURN_NATIVE'] must be a bool, got {return_native!r}."
        )

    telemetry_hook = config.get("TELEMETRY_HOOK", None)
    if telemetry_hook is not None and not callable(telemetry_hook):
        raise ValueError("STOCHELO['TELEMETRY_HOOK'] must be callable or None.")

    pool_max_size = config.get("ASYNC_POOL_MAX_SIZE", 16)
    if isinstance(pool_max_size, bool) or not isinstance(pool_max_size, int) or pool_max_size < 1:
        raise ValueError(
            f"STOCHELO['ASYNC_POOL_MAX_SIZE'] must be an integer >= 1, got {pool_max_size!r}."
        )
    pool_idle_timeout = _validate_pool_timeout_setting(
        "ASYNC_POOL_IDLE_TIMEOUT", config.get("ASYNC_POOL_IDLE_TIMEOUT", 300.0)
    )
    pool_max_lifetime = _validate_pool_timeout_setting(
        "ASYNC_POOL_MAX_LIFETIME", config.get("ASYNC_POOL_MAX_LIFETIME", 3600.0)
    )
    pool_acquire_timeout = _validate_pool_timeout_setting(
        "ASYNC_POOL_ACQUIRE_TIMEOUT", config.get("ASYNC_POOL_ACQUIRE_TIMEOUT", 30.0)
    )

    return {
        "ENABLED": enabled,
        "DIRECT_DRIVER": direct_driver,
        "SHADOW_SAMPLE_RATE": sample_rate,
        "SHADOW_ON_MISMATCH": on_mismatch,
        "SHADOW_RETURN_NATIVE": return_native,
        "TELEMETRY_HOOK": telemetry_hook,
        "ASYNC_POOL_MAX_SIZE": pool_max_size,
        "ASYNC_POOL_IDLE_TIMEOUT": pool_idle_timeout,
        "ASYNC_POOL_MAX_LIFETIME": pool_max_lifetime,
        "ASYNC_POOL_ACQUIRE_TIMEOUT": pool_acquire_timeout,
    }


def apply_stochelo_settings(raw_config: Any) -> dict[str, Any]:
    register_fork_handler()
    parsed = parse_stochelo_settings(raw_config)
    set_telemetry_hook(parsed["TELEMETRY_HOOK"])

    if not parsed["ENABLED"]:
        disable_direct_driver()
        disable_shadow_check()
        return parsed

    install_stochelo()
    configure_async_pool(
        max_size=parsed["ASYNC_POOL_MAX_SIZE"],
        idle_timeout_secs=parsed["ASYNC_POOL_IDLE_TIMEOUT"],
        max_lifetime_secs=parsed["ASYNC_POOL_MAX_LIFETIME"],
        acquire_timeout_secs=parsed["ASYNC_POOL_ACQUIRE_TIMEOUT"],
    )

    if parsed["DIRECT_DRIVER"]:
        enable_direct_driver()
    else:
        disable_direct_driver()

    if parsed["SHADOW_SAMPLE_RATE"] > 0.0:
        enable_shadow_check(
            sample_rate=parsed["SHADOW_SAMPLE_RATE"],
            on_mismatch=parsed["SHADOW_ON_MISMATCH"],
            return_native=parsed["SHADOW_RETURN_NATIVE"],
            telemetry_hook=parsed["TELEMETRY_HOOK"],
        )
    else:
        disable_shadow_check()

    return parsed


class StocheloConfig(AppConfig):
    name = "stochelo"
    verbose_name = "Stochelo"
    default = True

    def ready(self) -> None:
        raw_config = getattr(settings, "STOCHELO", {})
        apply_stochelo_settings(raw_config)
