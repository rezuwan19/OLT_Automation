"""Driver registry for multi-brand OLT implementations."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from olt_auto.drivers.base import BaseOLTDriver
from olt_auto.drivers.cdata_epon import CDataEPONDriver
from olt_auto.drivers.hsgq_epon import HSGQEPONDriver
from olt_auto.drivers.vsol_epon import VSOLEPONDriver

PLANNED_BRANDS: tuple[str, ...] = (
    "cdata_epon",
    "vsol_epon",
    "hsgq_epon",
    "bdcom_epon",
    "cdata_gpon",
)

_DRIVER_REGISTRY: dict[str, type[BaseOLTDriver]] = {}


class UnsupportedOLTBrandError(KeyError):
    """Raised when no driver is registered for the requested OLT brand."""


def normalize_brand_key(brand: str) -> str:
    """Normalize a brand identifier (e.g. 'C-Data EPON' -> 'cdata_epon')."""
    normalized = brand.strip().lower().replace("-", "_").replace(" ", "_")
    return normalized.replace("c_data", "cdata")


def register_driver(brand: str, driver_cls: type[BaseOLTDriver]) -> None:
    """Register an OLT driver class under a normalized brand key."""
    if not isinstance(driver_cls, type) or not issubclass(driver_cls, BaseOLTDriver):
        raise TypeError(f"{driver_cls!r} must be a subclass of BaseOLTDriver")
    key = normalize_brand_key(brand)
    if not key:
        raise ValueError("Brand key must not be empty")
    _DRIVER_REGISTRY[key] = driver_cls


def driver(brand: str) -> Callable[[type[BaseOLTDriver]], type[BaseOLTDriver]]:
    """Class decorator to register an OLT driver for a brand key."""

    def _decorator(cls: type[BaseOLTDriver]) -> type[BaseOLTDriver]:
        register_driver(brand, cls)
        return cls

    return _decorator


def get_driver_class(brand: str) -> type[BaseOLTDriver]:
    """Return the registered driver class for `brand`."""
    key = normalize_brand_key(brand)
    if key not in _DRIVER_REGISTRY:
        supported = ", ".join(sorted(_DRIVER_REGISTRY)) or "none"
        raise UnsupportedOLTBrandError(
            f"Unsupported OLT brand '{brand}' (normalized: '{key}'). Registered: {supported}"
        )
    return _DRIVER_REGISTRY[key]


def get_driver(brand: str, **kwargs: Any) -> BaseOLTDriver:
    """Instantiate and return a registered OLT driver for `brand`."""
    driver_cls = get_driver_class(brand)
    return driver_cls(**kwargs)


def list_supported_brands() -> list[str]:
    """Return sorted list of currently registered OLT brand keys."""
    return sorted(_DRIVER_REGISTRY)


register_driver("cdata_epon", CDataEPONDriver)
register_driver("vsol_epon", VSOLEPONDriver)
register_driver("hsgq_epon", HSGQEPONDriver)
