# Cdata EPON MIB Reference

This document summarizes the SNMP OIDs, table structures, index conventions, data types, and unit/scaling rules extracted from the Cdata MIB files for EPON OLT/ONU management, along with a brief inventory of the GPON MIBs for future reference.

---

## 1. MIB File Inventory

Source directory: `C:\Users\rezuw\.gemini\antigravity\brain\ed538f52-2e77-49f3-8ae2-44d58bf2647e\scratch\mib_files\mib file\`

### 1.1 EPON MIBs (`epon mib\`)
| File | Size | Module Name | Root OID(s) | Purpose |
| :--- | :--- | :--- | :--- | :--- |
| `IF-MIB.mib` | 73,760 B | `IF-MIB` | `1.3.6.1.2.1.31` (`ifMIB`), `1.3.6.1.2.1.2` (`interfaces`) | Standard RFC 2863 interface MIB (`ifTable`, `ifXTable`). |
| `NSCRTV-FTTX-EPON-MIB.mib` | 333,848 B | `NSCRTV-FTTX-EPON-MIB` | `1.3.6.1.4.1.17409` (`nscrtvRoot`), `1.3.6.1.4.1.17409.2.3` (`eponTree`) | Core Chinese SARFT/NSCRTV EPON MIB: OLT, board, SNI, PON port, PON optical DDM, ONU info/status/distance/LLID/SN, ONU optical DDM, UNI, VLAN, QoS, alarms. |
| `NSCRTV-PON-TREE-EXT-MIB.my` | 293,800 B | `NSCRTV-PON-TREE-EXT-MIB` | `1.3.6.1.4.1.34592.1.3.100` (`nscrtvPonTreeExt`, under `pon 100`) | Vendor-extended PON tree MIB (enterprise `34592`): extended PON port info, SNI optical DDM, `onuMacAddressTable`, `onuRegInfoTable`, `uniLearnedMacAddrTable`, service ports, DHCP/ARP/L3/IGMP/ACL. |

### 1.2 GPON MIBs (`gpon mib\`, Brief Inventory for Future Reference)
| File | Size | Module Name | Root OID(s) | Purpose |
| :--- | :--- | :--- | :--- | :--- |
| `IF-MIB.mib` | 73,760 B | `IF-MIB` | `1.3.6.1.2.1.31`, `1.3.6.1.2.1.2` | Standard RFC 2863 interface MIB (identical to EPON copy). |
| `NSCRTV-FTTX-GPON-MIB.mib` | 150,287 B | `NSCRTV-FTTX-GPON-MIB` | `1.3.6.1.4.1.17409.2.2.12` (`gponAlarmTree`), `1.3.6.1.4.1.17409.2.8` (`gponTree`) | Core GPON MIB: `gponPonPortObjects` (`gponTree.3`), `gponOnuObjects` (`gponTree.4`: `gponOnuInfoTable`, `onuInfoSoftwareTable`, `onuIpHostTable`, `onuCapabilityTable`, `onuAuthenticationConfigTable`, `onuAutoFindTable`), `gponUniObjects` (`gponTree.5`), `gponProfileObjects` (`gponTree.11`: DBA/Line/Srv profiles). |
| `NSCRTV-PON-TREE-EXT-MIB.my` | 192,228 B | `NSCRTV-PON-TREE-EXT-MIB` | `1.3.6.1.4.1.34592.1.3.100` (`nscrtvPonTreeExt`) | GPON-trimmed version of the vendor extension MIB (system, SNI optical DDM, `ponPortInfoExtTable`, VLAN, DHCP, ARP, L3). |

---

## 2. Index Conventions & Bit-Packing

Both `NSCRTV-FTTX-EPON-MIB` (`EponDeviceIndex`, `EponCardIndex`, `EponPortIndex`) and `NSCRTV-PON-TREE-EXT-MIB` (`NscrtvPonExtDeviceIndex`, `NscrtvPonExtCardIndex`, `NscrtvPonPortIndex`) use identical 32-bit packed integer conventions.

### 2.1 `EponDeviceIndex` / `NscrtvPonExtDeviceIndex` (`Unsigned32`)
4-byte packed integer (MSB to LSB):

```text
+----------------+----------------+----------------+----------------+
| OLT Device (8) |  OLT Card (8)  |  PON Port (8)  |   ONU Num (8)  |
|  bits 31..24   |  bits 23..16   |   bits 15..8   |    bits 7..0   |
+----------------+----------------+----------------+----------------+
```

- **OLT Device** (bits 31..24): Must not be `0` (typically `1`).
- **OLT Card** (bits 23..16): Matches the LSB of `EponCardIndex` (see §2.2). Set to `0` for fixed/non-modular OLTs, or `0x3F` (`63`) for trunks.
- **PON Port** (bits 15..8): 1-based PON port number (`>= 1`).
- **ONU Num** (bits 7..0): 1-based ONU logical ID (`1..64` / `1..128` depending on hardware), or `0` when addressing the OLT PON port / SNI / OLT device itself.

**Encoding / Decoding:**
```python
device_index = (olt_device << 24) | (olt_card << 16) | (pon_port << 8) | onu_num

olt_device = (device_index >> 24) & 0xFF
olt_card   = (device_index >> 16) & 0xFF
pon_port   = (device_index >> 8)  & 0xFF
onu_num    = device_index & 0xFF
```

**Examples:**
- OLT 1, Card 0 (fixed), PON 1, Port-level (`onu_num=0`): `0x01000100` = `16777472`
- OLT 1, Card 0 (fixed), PON 1, ONU 1: `0x01000101` = `16777473`
- OLT 1, Card 1 (slot 1), PON 2, ONU 5: `0x01010205` = `16843269`

### 2.2 `EponCardIndex` / `NscrtvPonExtCardIndex` (`Unsigned32`)
4-byte packed integer (MSB to LSB):
- Bytes 3..1 (bits 31..8): Reserved (`0x00`).
- Byte 0 (bits 7..0):
  - **Sub-slot** (bits 7..6, 2 bits): 1-based (`1..3`), or `0` if no sub-slot.
  - **Main-slot** (bits 5..0, 6 bits): 1-based (`1..62`), `0` for fixed/non-modular device, `0x3F` (`63`) for trunk.
- Example: Main-slot 10, no sub-slot = `0x0000000A` (`10`); Main-slot 2, sub-slot 1 = `0x00000042` (`66`).

### 2.3 `EponPortIndex` / `NscrtvPonPortIndex`
- 1-based port number (`1..2147483647` in `EponPortIndex`, `0..255` in `NscrtvPonPortIndex`). `0` indicates port index is not applicable.

---

## 3. EPON ONU MAC Address Tables

### 3.1 ONU Registered PON MAC Address (`onuInfoTable`)
Each ONU's primary PON MAC address is stored directly in `onuInfoTable` (`NSCRTV-FTTX-EPON-MIB`):
- **OID**: `1.3.6.1.4.1.17409.2.3.4.1.1.7` (`onuMacAddress`)
- **Syntax**: `MacAddress` (`OCTET STRING (SIZE (6))`), `read-only`
- **Index**: `onuDeviceIndex` (`EponDeviceIndex`)

### 3.2 `onuMacAddressTable` (`NSCRTV-PON-TREE-EXT-MIB`)
Maps learned MAC addresses + VLAN IDs to the owning ONU `NscrtvPonExtDeviceIndex`.
- **Table OID**: `1.3.6.1.4.1.34592.1.3.100.12.2.1`
- **Entry OID**: `1.3.6.1.4.1.34592.1.3.100.12.2.1.1`
- **Index**: `{ onuMacAddrIndex, onuMacAddrVlanIdIndex }` (6-byte MAC as 6 OID sub-identifiers + integer VLAN ID)

| Column | OID | Syntax | Access | Description |
| :--- | :--- | :--- | :--- | :--- |
| `onuMacAddrIndex` | `1.3.6.1.4.1.34592.1.3.100.12.2.1.1.1` | `MacAddress` | `not-accessible` | Learned MAC address (index). |
| `onuMacAddrVlanIdIndex` | `1.3.6.1.4.1.34592.1.3.100.12.2.1.1.2` | `Integer32` | `not-accessible` | VLAN ID (index). |
| `onuMacAddrDeviceIndex` | `1.3.6.1.4.1.34592.1.3.100.12.2.1.1.3` | `NscrtvPonExtDeviceIndex` | `read-only` | Packed `DeviceIndex` identifying OLT/Card/PON/ONU. |
| `onuMacAddr` | `1.3.6.1.4.1.34592.1.3.100.12.2.1.1.4` | `MacAddress` | `read-only` | Learned MAC address. |

### 3.3 `uniLearnedMacAddrTable` (`NSCRTV-PON-TREE-EXT-MIB`)
Client MAC addresses learned behind an ONU's UNI port.
- **Table OID**: `1.3.6.1.4.1.34592.1.3.100.13.1`
- **Entry OID**: `1.3.6.1.4.1.34592.1.3.100.13.1.1`
- **Index**: `{ uniLearnedMacAddrDeviceIndex, uniLearnedMacAddrCardIndex, uniLearnedMacAddrPortIndex, uniLearnedMacAddrIndex }`

| Column | OID | Syntax | Access | Description |
| :--- | :--- | :--- | :--- | :--- |
| `uniLearnedMacAddrDeviceIndex` | `1.3.6.1.4.1.34592.1.3.100.13.1.1.1` | `NscrtvPonExtDeviceIndex` | `not-accessible` | ONU `DeviceIndex`. |
| `uniLearnedMacAddrCardIndex` | `1.3.6.1.4.1.34592.1.3.100.13.1.1.2` | `NscrtvPonExtCardIndex` | `not-accessible` | ONU card index (`0` for fixed). |
| `uniLearnedMacAddrPortIndex` | `1.3.6.1.4.1.34592.1.3.100.13.1.1.3` | `NscrtvPonPortIndex` | `not-accessible` | ONU UNI port number. |
| `uniLearnedMacAddrIndex` | `1.3.6.1.4.1.34592.1.3.100.13.1.1.4` | `Integer32` | `not-accessible` | Entry sequence index. |
| `uniLearnedMacAddr` | `1.3.6.1.4.1.34592.1.3.100.13.1.1.5` | `MacAddress` | `read-only` | Learned client MAC address. |

### 3.4 `uniMacAddressTable` (`NSCRTV-FTTX-EPON-MIB`)
UNI static/dynamic MAC forwarding entries.
- **Table OID**: `1.3.6.1.4.1.17409.2.3.5.2.2`
- **Entry OID**: `1.3.6.1.4.1.17409.2.3.5.2.2.1`
- **Index**: `{ uniMacAddrIndex (MacAddress), uniMacAddrVlanIdIndex (INTEGER) }`

| Column | OID | Syntax | Access | Description |
| :--- | :--- | :--- | :--- | :--- |
| `uniMacAddrIndex` | `1.3.6.1.4.1.17409.2.3.5.2.2.1.1` | `MacAddress` | `not-accessible` | MAC address (index). |
| `uniMacAddrVlanIdIndex` | `1.3.6.1.4.1.17409.2.3.5.2.2.1.2` | `INTEGER (1..2147483647)` | `not-accessible` | VLAN ID (index). |
| `uniMacAddrType` | `1.3.6.1.4.1.17409.2.3.5.2.2.1.3` | `INTEGER` (`static(1)`, `dynamic(2)`, `other(3)`) | `read-create` | Entry type. |
| `uniMacAddrPortId` | `1.3.6.1.4.1.17409.2.3.5.2.2.1.4` | `OCTET STRING (SIZE (2))` | `read-create` | Byte 0 = slot ID (`0` if fixed), Byte 1 = port ID. |
| `uniMacAddrRowStatus` | `1.3.6.1.4.1.17409.2.3.5.2.2.1.5` | `RowStatus` | `read-create` | Row status. |

### 3.5 ONU Authentication & Auto-Find MACs (`NSCRTV-FTTX-EPON-MIB`)
- `onuAuthenticationPreConfigTable` (`1.3.6.1.4.1.17409.2.3.4.5.2`), indexed by `onuAuthenOnuId` (`EponDeviceIndex`):
  - `onuAuthenMacAddress` (`1.3.6.1.4.1.17409.2.3.4.5.2.1.2`, `MacAddress`, `read-create`)
  - `onuAuthenAction` (`1.3.6.1.4.1.17409.2.3.4.5.2.1.3`, `accept(1)` / `reject(2)`)
- `onuAutoFindTable` (`1.3.6.1.4.1.17409.2.3.4.6`), indexed by `onuAutoFindOnuIndex` (`EponDeviceIndex`):
  - `onuAutoFindMacAddress` (`.2`, `MacAddress`, `read-only`)
  - `onuAutoFindTime` (`.3`, `TimeTicks`, `read-only`)
  - `onuAutoFindAuthenLOID` (`.4`, `OCTET STRING (SIZE(1..24))`, `read-only`)
  - `onuAutoFindAuthenPassword` (`.5`, `OCTET STRING (SIZE(0..12))`, `read-only`)

---

## 4. ONU Online/Offline Status, Distance, and Serial/LLID Mapping

### 4.1 `onuInfoTable` (`NSCRTV-FTTX-EPON-MIB`)
Primary ONU inventory, status, distance, LLID, and serial/model table.
- **Table OID**: `1.3.6.1.4.1.17409.2.3.4.1`
- **Entry OID**: `1.3.6.1.4.1.17409.2.3.4.1.1`
- **Index**: `onuDeviceIndex` (`EponDeviceIndex`, `1..2147483647`)

| Column | OID | Syntax | Units / Enum | Access | Notes |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `onuDeviceIndex` | `1.3.6.1.4.1.17409.2.3.4.1.1.1` | `EponDeviceIndex` | — | `not-accessible` | Packed OLT/Card/PON/ONU index. |
| `onuName` | `1.3.6.1.4.1.17409.2.3.4.1.1.2` | `DisplayString` | — | `read-write` | ONU description/name. |
| `onuType` | `1.3.6.1.4.1.17409.2.3.4.1.1.3` | `INTEGER` | `fixed(1)`, `chassisBased(2)` | `read-only` | Form factor. |
| `onuMacAddress` | `1.3.6.1.4.1.17409.2.3.4.1.1.7` | `MacAddress` | — | `read-only` | ONU PON MAC address. |
| `onuOperationStatus` | `1.3.6.1.4.1.17409.2.3.4.1.1.8` | `INTEGER` | `up(1)`, `down(2)`, `testing(3)` | `read-only` | **Online/offline status**. |
| `onuAdminStatus` | `1.3.6.1.4.1.17409.2.3.4.1.1.9` | `INTEGER` | `up(1)`, `down(2)`, `testing(3)` | `read-write` | Administrative state. |
| `onuChipVendor` | `1.3.6.1.4.1.17409.2.3.4.1.1.10` | `DisplayString` | — | `read-only` | Chipset vendor. |
| `onuChipType` | `1.3.6.1.4.1.17409.2.3.4.1.1.11` | `DisplayString` | — | `read-only` | Chipset model. |
| `onuChipVersion` | `1.3.6.1.4.1.17409.2.3.4.1.1.12` | `DisplayString` | — | `read-only` | Chipset version. |
| `onuSoftwareVersion` | `1.3.6.1.4.1.17409.2.3.4.1.1.13` | `DisplayString` | — | `read-only` | ONU software version. |
| `onuFirmwareVersion` | `1.3.6.1.4.1.17409.2.3.4.1.1.14` | `DisplayString` | — | `read-only` | ONU firmware version. |
| `onuTestDistance` | `1.3.6.1.4.1.17409.2.3.4.1.1.15` | `INTEGER` | `Meter` (1 m) | `read-only` | **Fiber distance in meters**. |
| `onuLlidId` | `1.3.6.1.4.1.17409.2.3.4.1.1.16` | `INTEGER` | — | `read-only` | **EPON Logical Link ID (LLID)**. |
| `resetONU` | `1.3.6.1.4.1.17409.2.3.4.1.1.17` | `INTEGER` | `reset(1)` | `read-write` | Write `1` to reboot ONU. |
| `onuTimeSinceLastRegister` | `1.3.6.1.4.1.17409.2.3.4.1.1.18` | `Counter32` | `seconds` | `read-only` | Uptime since last registration. |
| `onuVendorId` | `1.3.6.1.4.1.17409.2.3.4.1.1.25` | `DisplayString` | — | `read-only` | ONU vendor ID. |
| `onuModelId` | `1.3.6.1.4.1.17409.2.3.4.1.1.26` | `DisplayString` | — | `read-only` | ONU model ID. |
| `onuHardwareVersion` | `1.3.6.1.4.1.17409.2.3.4.1.1.27` | `DisplayString` | — | `read-only` | ONU hardware version. |
| `onuSn` | `1.3.6.1.4.1.17409.2.3.4.1.1.28` | `DisplayString` | — | `read-only` | **ONU serial number**. |
| `onuTimeLastRegister` | `1.3.6.1.4.1.17409.2.3.4.1.1.29` | `TimeTicks` | 1/100 s | `read-only` | Timestamp of last registration. |

### 4.2 `onuRegInfoTable` (`NSCRTV-PON-TREE-EXT-MIB`)
Registration history, online/offline timestamps, and offline reason.
- **Table OID**: `1.3.6.1.4.1.34592.1.3.100.12.3.1`
- **Entry OID**: `1.3.6.1.4.1.34592.1.3.100.12.3.1.1`
- **Index**: `onuRegInfoDeviceIndex` (`NscrtvPonExtDeviceIndex`)

| Column | OID | Syntax | Access | Description |
| :--- | :--- | :--- | :--- | :--- |
| `onuRegInfoDeviceIndex` | `1.3.6.1.4.1.34592.1.3.100.12.3.1.1.1` | `NscrtvPonExtDeviceIndex` | `not-accessible` | Packed ONU `DeviceIndex`. |
| `onuRegInfoRegTimes` | `1.3.6.1.4.1.34592.1.3.100.12.3.1.1.2` | `Unsigned32` | `read-only` | Registration count. |
| `onuRegInfoDeregTimes` | `1.3.6.1.4.1.34592.1.3.100.12.3.1.1.3` | `Unsigned32` | `read-only` | Deregistration count. |
| `onuRegInfoOnlineDate` | `1.3.6.1.4.1.34592.1.3.100.12.3.1.1.4` | `DateAndTime` | `read-only` | Last online timestamp. |
| `onuRegInfoOfflineDate` | `1.3.6.1.4.1.34592.1.3.100.12.3.1.1.5` | `DateAndTime` | `read-only` | Last offline timestamp. |
| `onuRegInfoOnlineDuration` | `1.3.6.1.4.1.34592.1.3.100.12.3.1.1.6` | `Unsigned32` | `read-only` | Online duration. |
| `onuRegInfoOfflineReason` | `1.3.6.1.4.1.34592.1.3.100.12.3.1.1.7` | `OCTET STRING` | `read-only` | Last offline reason (e.g., dying gasp, LOS). |
| `onuRegInfoModelId` | `1.3.6.1.4.1.34592.1.3.100.12.3.1.1.8` | `DisplayString` | `read-only` | ONU model ID. |

*(Note: `servicePortEponCfgInfoOnuOnlineState` at `1.3.6.1.4.1.34592.1.3.100.18.2.1.13` also exposes `NscrtvPonExtOnuOnlineState` per service port.)*

---

## 5. ONU Optical Power (DDM/DOM) & OLT PON Port Optical Info

### 5.1 ONU DDM/DOM: `onuPonPortOpticalTransmissionPropertyTable` (`NSCRTV-FTTX-EPON-MIB`)
- **Table OID**: `1.3.6.1.4.1.17409.2.3.4.2`
- **Entry OID**: `1.3.6.1.4.1.17409.2.3.4.2.1`
- **Index**: `{ onuPonPortOpticalTransmissionPropertyDeviceIndex, onuPonPortOpticalTransmissionPropertyCardIndex, onuPonPortOpticalTransmissionPropertyPortIndex }`
  - For **ONU**: `DeviceIndex` = packed ONU `EponDeviceIndex` (`onu_num >= 1`); `CardIndex` = `0` (if non-modular ONU); `PortIndex` = PON port on ONU (typically `1`).
  - For **OLT** (if queried via this table): `OnuNum` in `DeviceIndex` = `0`, and `CardIndex` / `PortIndex` = `65535` (per MIB description; note `SYNTAX INTEGER (1..2147483647)` in the MIB).

| Column | OID | Syntax | MIB `UNITS` | Scaling Rule |
| :--- | :--- | :--- | :--- | :--- |
| `onuPonPortOpticalTransmissionPropertyDeviceIndex` | `1.3.6.1.4.1.17409.2.3.4.2.1.1` | `EponDeviceIndex` | — | Index (`not-accessible`). |
| `onuPonPortOpticalTransmissionPropertyCardIndex` | `1.3.6.1.4.1.17409.2.3.4.2.1.2` | `INTEGER` | — | Index (`not-accessible`). |
| `onuPonPortOpticalTransmissionPropertyPortIndex` | `1.3.6.1.4.1.17409.2.3.4.2.1.3` | `INTEGER` | — | Index (`not-accessible`). |
| `onuReceivedOpticalPower` | `1.3.6.1.4.1.17409.2.3.4.2.1.4` | `INTEGER` | `centi-dBm` | `raw / 100.0` → **dBm** (e.g., `-1850` = `-18.50 dBm`). |
| `onuTramsmittedOpticalPower` *(note MIB typo)* | `1.3.6.1.4.1.17409.2.3.4.2.1.5` | `INTEGER` | `centi-dBm` | `raw / 100.0` → **dBm** (e.g., `230` = `2.30 dBm`). |
| `onuBiasCurrent` | `1.3.6.1.4.1.17409.2.3.4.2.1.6` | `INTEGER` | `centi-mA` | `raw / 100.0` → **mA** (e.g., `1250` = `12.50 mA`). |
| `onuWorkingVoltage` | `1.3.6.1.4.1.17409.2.3.4.2.1.7` | `INTEGER` | `centi-mV` | `raw / 100.0` → **mV** (`raw / 100000.0` → **V**; verify on live hardware as some firmware reports 0.1 mV or 1 mV). |
| `onuWorkingTemperature` | `1.3.6.1.4.1.17409.2.3.4.2.1.8` | `INTEGER` | `Centi-degree centigrade` | `raw / 100.0` → **°C** (e.g., `4250` = `42.50 °C`). |

### 5.2 OLT PON Port Optical Info: `ponPortOpticalTransmissionPropertyTable` (`NSCRTV-FTTX-EPON-MIB`)
SFP/DDM readings for the OLT's own PON optical module.
- **Table OID**: `1.3.6.1.4.1.17409.2.3.3.5`
- **Entry OID**: `1.3.6.1.4.1.17409.2.3.3.5.1`
- **Index**: `{ ponOpDeviceIndex, ponOpCardIndex, ponOpPortIndex }`

| Column | OID | Syntax | MIB `UNITS` | Access | Scaling Rule |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `ponOpDeviceIndex` | `1.3.6.1.4.1.17409.2.3.3.5.1.1` | `INTEGER (1..2147483647)` | — | `read-only` | OLT device index. |
| `ponOpCardIndex` | `1.3.6.1.4.1.17409.2.3.3.5.1.2` | `EponCardIndex` | — | `read-only` | OLT card/slot index. |
| `ponOpPortIndex` | `1.3.6.1.4.1.17409.2.3.3.5.1.3` | `EponPortIndex` | — | `read-only` | OLT PON port index. |
| `ponOpVcc` | `1.3.6.1.4.1.17409.2.3.3.5.1.4` | `INTEGER` | `centi-mV` | `read-only` | `raw / 100.0` → **mV** (verify against live OLT). |
| `ponOpBias` | `1.3.6.1.4.1.17409.2.3.3.5.1.5` | `INTEGER` | `centi-mA` | `read-only` | `raw / 100.0` → **mA**. |
| `ponOpTxPower` | `1.3.6.1.4.1.17409.2.3.3.5.1.6` | `INTEGER` | `centi-dBm` | `read-only` | `raw / 100.0` → **dBm**. |
| `ponOpRxPower` | `1.3.6.1.4.1.17409.2.3.3.5.1.7` | `INTEGER` | `centi-dBm` | `read-only` | `raw / 100.0` → **dBm**. |

*(Note: `ponPortOpticalTransmissionPropertyTable` does not define a temperature column; `sniPortOpticalTransmissionPropertyTable` at `1.3.6.1.4.1.34592.1.3.100.2.2` in `NSCRTV-PON-TREE-EXT-MIB` includes `sniOpTemperature` in `Centi-degree centigrade` for SNI ports.)*

### 5.3 OLT PON Port Received Power per ONU: `ponPortOpticalRxPowerTable` (`NSCRTV-FTTX-EPON-MIB`)
Measures the upstream optical power from a specific ONU as received at the OLT PON port.
- **Table OID**: `1.3.6.1.4.1.17409.2.3.3.6`
- **Entry OID**: `1.3.6.1.4.1.17409.2.3.3.6.1`
- **Index**: `ponOpRxOfOnuDeviceIndex` (`EponDeviceIndex`)

| Column | OID | Syntax | MIB `UNITS` | Access | Scaling Rule |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `ponOpRxOfOnuDeviceIndex` | `1.3.6.1.4.1.17409.2.3.3.6.1.1` | `EponDeviceIndex` | — | `not-accessible` | Packed ONU `DeviceIndex`. |
| `ponOpRxPowerOfOnu` | `1.3.6.1.4.1.17409.2.3.3.6.1.2` | `INTEGER` | `centi-dBm` | `read-only` | `raw / 100.0` → **dBm**. |

### 5.4 OLT PON Port Status & ONU Counts (`ponPortInfoTable` & `ponPortInfoExtTable`)
- `ponPortInfoTable` (`1.3.6.1.4.1.17409.2.3.3.1`, `NSCRTV-FTTX-EPON-MIB`), indexed by `{ ponDeviceIndex, ponCardIndex, ponPortIndex }`:
  - `ponPortType` (`.4`): `ge-epon(1)`, `tenge-epon(2)`, `gpon(3)`, `other(4)`
  - `ponOperationStatus` (`.5`): `up(1)`, `down(2)`, `testing(3)`
  - `ponPortAdminStatus` (`.6`): `enable(1)`, `disable(2)`
  - `ponPortMaxOnuNumSupport` (`.7`): `INTEGER`
  - `ponPortUpOnuNum` (`.8`): `INTEGER` (online ONU count on this PON port)
  - `ponPortName` (`.21`): `DisplayString`
- `ponPortInfoExtTable` (`1.3.6.1.4.1.34592.1.3.100.3.1`, `NSCRTV-PON-TREE-EXT-MIB`), indexed by `{ ponInfoExtDeviceIndex, ponInfoExtCardIndex, ponInfoExtPortIndex }`:
  - `ponPortInfoExtLinkUpTime` (`.8`, `DateAndTime`), `ponPortInfoExtLinkDownTime` (`.9`, `DateAndTime`), `ponPortInfoOpticalAlarmProfile` (`.12`, `Integer32`).

---

## 6. Implementation & Polling Notes

1. **Exact MIB Symbol Typo**: `onuTramsmittedOpticalPower` (`1.3.6.1.4.1.17409.2.3.4.2.1.5`) is spelled `Tramsmitted` (with an `m`) in `NSCRTV-FTTX-EPON-MIB.mib`. Use numeric OIDs in SNMP queries to avoid MIB-parser name mismatches.
2. **Voltage Unit Verification**: Both `ponOpVcc` and `onuWorkingVoltage` declare `UNITS "centi-mV"` in the MIB (`0.01 mV`). In practice, some Cdata OLT firmware versions report `0.1 mV` or `1 mV` (e.g., `3300` for `3.3 V`). Validate against a live OLT CLI `show optical-info` output before finalizing the divisor.
3. **Walking `onuInfoTable` & `onuPonPortOpticalTransmissionPropertyTable`**: Both tables are indexed by the 32-bit packed `EponDeviceIndex`. Walking `.1.3.6.1.4.1.17409.2.3.4.1.1.8` (`onuOperationStatus`) or `.1.3.6.1.4.1.17409.2.3.4.2.1.4` (`onuReceivedOpticalPower`) yields all ONUs across all PON ports in a single `snmpwalk`/`GETBULK`, and the `(olt, card, pon, onu)` tuple can be decoded directly from the trailing OID index.
