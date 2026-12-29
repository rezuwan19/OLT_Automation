"""Multi-brand OLT driver abstractions and implementations."""

from olt_auto.drivers.base import (
    BaseOLTDriver,
    MacBindingRecord,
    OnuRecord,
    PonPortRecord,
)
from olt_auto.drivers.cdata_epon import (
    CDataEPONDriver,
    CDataSNMPError,
    pack_device_index,
    scale_centi,
    unpack_device_index,
)
from olt_auto.drivers.hsgq_epon import (
    HSGQEPONDriver,
    HSGQSNMPError,
    decode_hsgq_index,
    encode_hsgq_index,
    scale_hsgq_centi,
    scale_hsgq_voltage_mv,
)
from olt_auto.drivers.registry import (
    PLANNED_BRANDS,
    UnsupportedOLTBrandError,
    driver,
    get_driver,
    get_driver_class,
    list_supported_brands,
    register_driver,
)
from olt_auto.drivers.vsol_epon import (
    VSOLEPONDriver,
    VSOLSNMPError,
    parse_vsol_float,
    parse_vsol_power_dbm,
    parse_vsol_voltage_mv,
)

__all__ = [
    "PLANNED_BRANDS",
    "BaseOLTDriver",
    "CDataEPONDriver",
    "CDataSNMPError",
    "HSGQEPONDriver",
    "HSGQSNMPError",
    "MacBindingRecord",
    "OnuRecord",
    "PonPortRecord",
    "UnsupportedOLTBrandError",
    "VSOLEPONDriver",
    "VSOLSNMPError",
    "decode_hsgq_index",
    "driver",
    "encode_hsgq_index",
    "get_driver",
    "get_driver_class",
    "list_supported_brands",
    "pack_device_index",
    "parse_vsol_float",
    "parse_vsol_power_dbm",
    "parse_vsol_voltage_mv",
    "register_driver",
    "scale_centi",
    "scale_hsgq_centi",
    "scale_hsgq_voltage_mv",
    "unpack_device_index",
]
