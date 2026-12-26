# VSOL EPON MIB Reference

This document summarizes the SNMP OIDs, table structures, index conventions, data types, and unit/scaling rules extracted from the VSOL MIB files (primarily `EPON_20250314.my` for V1600D EPON OLTs), along with a brief inventory of the VSOL GPON MIBs for future reference.

---

## 1. MIB File Inventory

Source directory: `C:\Users\rezuw\.gemini\antigravity\brain\ed538f52-2e77-49f3-8ae2-9e5e96ff9a8a\scratch\vsol_mib_files\` (actual path: `ed538f52-2e77-49f3-8ae2-44d58bf2647e\scratch\vsol_mib_files\`)

### 1.1 EPON MIB
| File | Size | Module / Header | Root OID(s) | Purpose |
| :--- | :--- | :--- | :--- | :--- |
| `EPON_20250314.my` | 10,118,077 B | `V1600D` (`V1600D_20250314.my`) | `1.3.6.1.4.1.37950` (`vsolution`), `.1` (`business`), `.1.1` (`devices`), `.1.1.5` (`v1600d`) | Full VSOL V1600D EPON OLT MIB: uplink/PON ports, `ponTransceiverTable`, `macAddrTable`, `onuListTable`, `onuAuthInfoTable`, `onuAuthInfo2Table`, `onlineOnuAuthInfoTable`, `onuMacTable`, `onuRecievePowerTable`, `onuSnInfoTable`, `opmDiagInfoTable`, `onuOpmDiagTable`, `onuOpmPowerTable`, `priPortMacTable`. |

### 1.2 GPON MIBs (Brief Inventory for Future Reference)
| File | Size | Module Name(s) | Root OID(s) | Purpose |
| :--- | :--- | :--- | :--- | :--- |
| `1 PORT GPON, March 13, 2025.my` | 1,580,291 B | `V1600GSwitch`, `V1600G` | `1.3.6.1.4.1.37950` (`vsolution`) | Switch/OLT-level GPON MIB (`ponPortConfigTable`, `ponPortLinkTable`, `ponMacTable`, `macAddrTable`, VLAN, QoS, IGMP). |
| `GPON-April 03, 2025.my` | 813,022 B | `V1600G` (ONU/Service extension) | `1.3.6.1.4.1.37950` (`vsolution`) | GPON ONU tables (`gOnuStaInfoTable`, `gOnuAuthInfoTable`, `gOnuOpticalInfoTable`, `gOnuDetailInfoTable`, T-CONT/GEM/service port tables). |

---

## 2. Index Conventions

Unlike C-Data's 32-bit packed `EponDeviceIndex`, VSOL `EPON_20250314.my` uses **explicit integer indexes** per table:

1. **OLT PON Port tables** (`ponPortConfigTable`, `ponPortLinkTable`, `ponTransceiverTable`, `onuNumberTable`):
   - Single 1-based integer index: `ponPortIndex` (`INTEGER (1..16)`).
2. **Primary ONU tables** (`onuAuthInfo2Table`, `onlineOnuAuthInfoTable`, `onuSnInfoTable`, `opmDiagInfoTable`, `onuOpmDiagTable`, `onuRttTable`, `onuInfoTable`):
   - **2-tuple index**: `{ pon_no, onu_no }` (both 1-based `Integer32`, e.g. `.1.1` = PON 1, ONU 1).
   - **Driver compatibility note**: For `BaseOLTDriver.device_index` compatibility with `LookupService` and `db/repository.py`, encode `(1 << 24) | (0 << 16) | (pon_no << 8) | onu_no` on ingest and unpack `(pon_no = (device_index >> 8) & 0xFF, onu_no = device_index & 0xFF)` when issuing targeted SNMP `GET`s on `.{pon_no}.{onu_no}`.
3. **Flat-indexed ONU tables** (`onuListTable`, `onuAuthInfoTable`, `onuRecievePowerTable`, `onuOpmPowerTable`):
   - Single flat `Integer32` index (`onuIndex`, `authInfoIndex`, `onuid`, `onuOpmPowerIndex`).
4. **MAC binding tables**:
   - `onuMacTable`: 3-tuple `{ onuMacPon, onuMacOnuId, onuMacNum }`.
   - `priPortMacTable`: 4-tuple `{ priPortMacPonS, priPortMacOnuS, priPortMacEthNoS, priPortMacIndex }`.
   - `macAddrTable`: single `macAddrIndex` (`Integer32`).

---

## 3. (1) OLT PON Ports & SFP Optical Metrics

### 3.1 `ponPortConfigTable` (`1.3.6.1.4.1.37950.1.1.5.10.1.2.1`)
- **Entry**: `1.3.6.1.4.1.37950.1.1.5.10.1.2.1.1`, **Index**: `{ ponPortIndex }` (`INTEGER (1..16)`)
- `ponPortIndex` (`.1`): `INTEGER (1..16)`, `read-write`
- `ponPortDescr` (`.2`): `OCTET STRING`, `read-write` (port description/name)
- `ponPortAdminStatus` (`.3`): `INTEGER { disable(0), enable(1) }`, `read-write`
- `ponPortDescr2` (`.14`): `OCTET STRING`, `read-write`

### 3.2 `ponPortLinkTable` (`1.3.6.1.4.1.37950.1.1.5.10.1.2.3`)
- **Entry**: `1.3.6.1.4.1.37950.1.1.5.10.1.2.3.1`, **Index**: `{ ponPortLinkIndex }` (`INTEGER (1..16)`)
- `ponPortLinkIndex` (`.1`): `INTEGER (1..16)`, `read-only`
- `ponPortLinkStatus` (`.2`): `INTEGER { down(0), up(1) }`, `read-only`
- `ponPortLinkSpeed` (`.3`): `OCTET STRING`, `read-only`

### 3.3 `onuNumberTable` (`1.3.6.1.4.1.37950.1.1.5.12.1.27`)
- **Entry**: `1.3.6.1.4.1.37950.1.1.5.12.1.27.1`, **Index**: `{ onuNumberPon }` (`Integer32`)
- `onuNumberPon` (`.1`): `Integer32`, `read-write`
- `onuNumberAll` (`.2`): `Integer32`, `read-write` (total registered ONUs on PON)
- `onuNumberOnline` (`.3`): `Integer32`, `read-write` (online ONU count on PON)

### 3.4 OLT PON SFP Optical Metrics: `ponTransceiverTable` (`1.3.6.1.4.1.37950.1.1.5.10.13.1`)
- **Entry**: `1.3.6.1.4.1.37950.1.1.5.10.13.1.1`, **Index**: `{ transceiverPonIndex }` (`INTEGER (1..16)`)

| Column | OID | Syntax | Access | Notes / Parsing |
| :--- | :--- | :--- | :--- | :--- |
| `transceiverPonIndex` | `1.3.6.1.4.1.37950.1.1.5.10.13.1.1.1` | `INTEGER (1..16)` | `read-only` | PON port index. |
| `tempperature` *(MIB typo)* | `1.3.6.1.4.1.37950.1.1.5.10.13.1.1.2` | `OCTET STRING` | `read-only` | SFP temperature string (e.g. `"45.20"` or `"45.20 C"`). |
| `voltage` | `1.3.6.1.4.1.37950.1.1.5.10.13.1.1.3` | `OCTET STRING` | `read-only` | SFP supply voltage string (V or mV; normalize to mV if `< 100` V). |
| `biasCurrent` | `1.3.6.1.4.1.37950.1.1.5.10.13.1.1.4` | `OCTET STRING` | `read-only` | SFP TX bias current string (mA). |
| `transmitPower` | `1.3.6.1.4.1.37950.1.1.5.10.13.1.1.5` | `OCTET STRING` | `read-only` | SFP TX optical power string (dBm, e.g. `"4.52"` or `"4.52 dBm"`). |

---

## 4. (2) ONU Inventory (MAC, SN, LLID, Name, Oper Status, Distance)

### 4.1 `onuAuthInfo2Table` (`1.3.6.1.4.1.37950.1.1.5.12.1.25`) — Recommended Primary Table
- **Entry**: `1.3.6.1.4.1.37950.1.1.5.12.1.25.1`, **Index**: `{ authInfoPonNo2, authInfoOnuNo2 }`

| Column | OID | Syntax | Enum / Format | Access | Notes |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `authInfoPonNo2` | `1.3.6.1.4.1.37950.1.1.5.12.1.25.1.1` | `Integer32` | `1..16` | `read-only` | PON port number. |
| `authInfoOnuNo2` | `1.3.6.1.4.1.37950.1.1.5.12.1.25.1.2` | `Integer32` | `1..64` | `read-only` | ONU ID on PON port. |
| `authInfoLlid2` | `1.3.6.1.4.1.37950.1.1.5.12.1.25.1.3` | `Integer32` | — | `read-only` | **EPON LLID**. |
| `lineStatus2` | `1.3.6.1.4.1.37950.1.1.5.12.1.25.1.4` | `INTEGER` | `offline(0)`, `online(1)` | `read-only` | **Oper status** (map `1 -> "up"`, `0 -> "down"`). |
| `onuMacAddr2` | `1.3.6.1.4.1.37950.1.1.5.12.1.25.1.5` | `OCTET STRING` | 6-byte binary or ASCII MAC | `read-only` | **ONU MAC address**. |
| `onutype2` | `1.3.6.1.4.1.37950.1.1.5.12.1.25.1.6` | `OCTET STRING` | — | `read-only` | ONU model/type string. |
| `authMode2` | `1.3.6.1.4.1.37950.1.1.5.12.1.25.1.8` | `INTEGER` | `none(0)`, `macAuth(1)`, `loidAuth(2)` | `read-only` | Auth mode. |
| `onuAuthInfoDescription2` | `1.3.6.1.4.1.37950.1.1.5.12.1.25.1.9` | `OCTET STRING` | — | `read-only` | **ONU name / description**. |
| `onuAuthInfoLoid2` | `1.3.6.1.4.1.37950.1.1.5.12.1.25.1.10` | `OCTET STRING` | — | `read-only` | LOID. |
| `onuAuthInfoRtt2` | `1.3.6.1.4.1.37950.1.1.5.12.1.25.1.12` | `INTEGER` | TQ (16 ns) | `read-only` | Round-trip time. |
| `onuAuthInfo2DeregReason` | `1.3.6.1.4.1.37950.1.1.5.12.1.25.1.15` | `INTEGER` | `wire_down(0)`, `power_off(1)`, ... | `read-only` | Last deregistration reason. |
| `onuAuthInfoDistance2` | `1.3.6.1.4.1.37950.1.1.5.12.1.25.1.17` | `Unsigned32` | Meters | `read-only` | **Fiber distance in meters**. |
| `onuAuthInfoLastRegTime` | `1.3.6.1.4.1.37950.1.1.5.12.1.25.1.18` | `OCTET STRING` | — | `read-only` | Last registration timestamp. |
| `onuAuthInfoLastDeregTime` | `1.3.6.1.4.1.37950.1.1.5.12.1.25.1.19` | `OCTET STRING` | — | `read-only` | Last deregistration timestamp. |
| `onuAuthInfoAliveTime` | `1.3.6.1.4.1.37950.1.1.5.12.1.25.1.20` | `OCTET STRING` | — | `read-only` | Uptime string. |

*(Note: `onlineOnuAuthInfoTable` at `1.3.6.1.4.1.37950.1.1.5.12.1.29` has the exact same 2-tuple index and columns `.1`..`.21`, filtered to online ONUs only. Legacy `onuAuthInfoTable` at `.12.1.12` uses a flat `authInfoIndex` and omits distance.)*

### 4.2 `onuSnInfoTable` (`1.3.6.1.4.1.37950.1.1.5.12.2.1.2`) — Hardware/Vendor/SN/Firmware
- **Entry**: `1.3.6.1.4.1.37950.1.1.5.12.2.1.2.1`, **Index**: `{ onuSnInfoPonIndex, onuSnInfoOnuIndex }`
- `onuVendorId` (`.3`, `OCTET STRING`), `onuModel` (`.4`, `OCTET STRING`), `onuID` (`.5`, `OCTET STRING` — ONU SN/ID), `onuHardwareVersion` (`.6`, `OCTET STRING`), `onuSoftwareVersion` (`.7`, `OCTET STRING`).

### 4.3 `onuRttTable` (`1.3.6.1.4.1.37950.1.1.5.12.1.17`)
- **Entry**: `1.3.6.1.4.1.37950.1.1.5.12.1.17.1`, **Index**: `{ onuRttPon, onuRttOnu }`
- `onuRttValue` (`.3`, `INTEGER`): RTT value (in Time Quanta, 1 TQ = 16 ns; ~1.6 m/TQ if converted, though `onuAuthInfoDistance2` already gives meters).

---

## 5. (3) ONU DDM/DOM Optical Power

### 5.1 `opmDiagInfoTable` (`1.3.6.1.4.1.37950.1.1.5.12.2.1.8`) — Recommended Primary DDM Table
- **Entry**: `1.3.6.1.4.1.37950.1.1.5.12.2.1.8.1`, **Index**: `{ opmDiagInfoPonIndex, opmDiagInfoOnuIndex }`

| Column | OID | Syntax | Access | Format & Scaling |
| :--- | :--- | :--- | :--- | :--- |
| `opmDiagInfoPonIndex` | `1.3.6.1.4.1.37950.1.1.5.12.2.1.8.1.1` | `Integer32` | `read-only` | PON port number. |
| `opmDiagInfoOnuIndex` | `1.3.6.1.4.1.37950.1.1.5.12.2.1.8.1.2` | `Integer32` | `read-only` | ONU ID. |
| `temperature` | `1.3.6.1.4.1.37950.1.1.5.12.2.1.8.1.3` | `OCTET STRING` | `read-only` | ASCII float string in **°C** (e.g. `"42.50"` or `"42.50 C"`). |
| `supplyVoltage` | `1.3.6.1.4.1.37950.1.1.5.12.2.1.8.1.4` | `OCTET STRING` | `read-only` | ASCII float string in **V** (e.g. `"3.31"` → multiply by `1000.0` for `voltage_mv`, or use as-is if already `> 100` mV). |
| `txBias` | `1.3.6.1.4.1.37950.1.1.5.12.2.1.8.1.5` | `OCTET STRING` | `read-only` | ASCII float string in **mA** (e.g. `"12.34"`). |
| `txPower` | `1.3.6.1.4.1.37950.1.1.5.12.2.1.8.1.6` | `OCTET STRING` | `read-only` | ASCII float string in **dBm** (e.g. `"2.15"` or `"2.15 dBm"`). |
| `rxPower` | `1.3.6.1.4.1.37950.1.1.5.12.2.1.8.1.7` | `OCTET STRING` | `read-only` | ASCII float string in **dBm** (e.g. `"-19.45"` or `"-19.45 dBm"`). |

### 5.2 `onuOpmDiagTable` (`1.3.6.1.4.1.37950.1.1.5.12.2.1.13`) — Alternate DDM Table
Same 2-tuple index `{ onuOpmDiagPonId, onuOpmDiageOnuId }` and `OCTET STRING` format:
- `onuOpmDiagTemperatue` *(MIB typo)* (`.3`), `onuOpmDiagVoltage` (`.4`), `onuOpmDiagTxBias` (`.5`), `onuOpmDiagTxPower` (`.6`), `onuOpmDiagRxPower` (`.7`).

### 5.3 `onuRecievePowerTable` (`1.3.6.1.4.1.37950.1.1.5.12.1.28`) — OLT-Side Received Power
- **Entry**: `1.3.6.1.4.1.37950.1.1.5.12.1.28.1`, **Index**: `{ onuid }` (`Integer32`, flat index)
- `onuid` (`.1`, `Integer32`), `onuMACAddr` (`.2`, `OCTET STRING`), `onuRecievepower` *(MIB typo)* (`.3`, `OCTET STRING`, dBm string).
- *(Note: `onuOpmPowerTable` at `1.3.6.1.4.1.37950.1.1.5.12.2.1.14` also exposes `onuOpmPowerRx` `.3` and `onuOpmPowerTx` `.4` as `INTEGER` indexed by `onuOpmPowerIndex`.)*

---

## 6. (4) Learned MAC Address Tables (ONU / UNI MAC Bindings)

### 6.1 `onuMacTable` (`1.3.6.1.4.1.37950.1.1.5.12.1.26`) — Recommended ONU/UNI MAC Table
- **Entry**: `1.3.6.1.4.1.37950.1.1.5.12.1.26.1`, **Index**: `{ onuMacPon, onuMacOnuId, onuMacNum }`

| Column | OID | Syntax | Access | Description |
| :--- | :--- | :--- | :--- | :--- |
| `onuMacPon` | `1.3.6.1.4.1.37950.1.1.5.12.1.26.1.1` | `Integer32` | `read-write` | PON port number. |
| `onuMacOnuId` | `1.3.6.1.4.1.37950.1.1.5.12.1.26.1.2` | `Integer32` | `read-write` | ONU ID. |
| `onuMacNum` | `1.3.6.1.4.1.37950.1.1.5.12.1.26.1.3` | `Integer32` | `read-write` | Entry sequence number on this ONU. |
| `onuMacVlan` | `1.3.6.1.4.1.37950.1.1.5.12.1.26.1.4` | `Integer32` | `read-write` | Learned VLAN ID. |
| `onuMacAddress` | `1.3.6.1.4.1.37950.1.1.5.12.1.26.1.5` | `OCTET STRING` | `read-write` | Learned client MAC address (6-byte binary or ASCII string). |
| `onuMacAge` | `1.3.6.1.4.1.37950.1.1.5.12.1.26.1.6` | `Integer32` | `read-write` | Aging timer. |

### 6.2 `macAddrTable` (`1.3.6.1.4.1.37950.1.1.5.10.3.2`) — OLT-Wide Switch MAC Table
- **Entry**: `1.3.6.1.4.1.37950.1.1.5.10.3.2.1`, **Index**: `{ macAddrIndex }` (`Integer32`)
- `macVlanId` (`.2`, `Integer32`), `macAddr` (`.3`, `OCTET STRING`), `macType` (`.4`, `static(0)` / `dynamic(1)`), `macPortId` (`.5`, `OCTET STRING`, port name e.g. `"EPON0/1"` or `"GE1"`).

---

## 7. Implementation & Polling Notes

1. **String-Encoded Optical Values (`OCTET STRING`)**: `ponTransceiverTable`, `opmDiagInfoTable`, `onuOpmDiagTable`, and `onuRecievePowerTable` all return `OCTET STRING` rather than scaled integers. Parse defensively: strip units (`dBm`, `mA`, `V`, `C`), extract the leading signed float with regex, and return `None` for `"N/A"`, `"--"`, `""`, or unparseable values.
2. **Voltage Normalization**: `opmDiagInfoTable.supplyVoltage` is typically reported in **Volts** (e.g. `"3.30"`) while `OnuRecord.voltage_mv` expects **millivolts**: if `0 < parsed_val < 100`, multiply by `1000.0` to convert V → mV.
3. **MAC Address Format**: VSOL `OCTET STRING` MAC columns may return either 6 raw bytes or an ASCII string (`"aa:bb:cc:dd:ee:ff"` / `"AA-BB-CC-DD-EE-FF"`). Handle both in the parser and normalize to lowercase `aa:bb:cc:dd:ee:ff`.
4. **Exact MIB Symbol Typos**: `ponTransceiverTable.tempperature`, `onuOpmDiagTable.onuOpmDiagTemperatue`, and `onuRecievePowerTable.onuRecievepower` — always query by numeric OID.
