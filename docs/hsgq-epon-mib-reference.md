# HSGQ-XE04R EPON OLT — SNMP & Automation Reference (Live-Verified)

- **Product Model**: `HSGQ-XE04R` (4× EPON PON, 4× GE, 4× 10G SFP+)
- **Firmware**: `HSGQ-XE04R_IR_V3.2.0C_Rel` (`IR_V3.2.0C_Rel`)
- **Enterprise OID**: `1.3.6.1.4.1.50224` (`sysObjectID`: `1.3.6.1.4.1.50224.3.1.1`)
- **Driver Key**: `hsgq_epon` (Telegram aliases: `hsgq`, `hsgq-epon`, `hsgq-xe04r`)

## Index Encoding
- `index = 16777216 + (pon * 256) + onu` (`0x01000000 | (pon << 8) | onu`)
- Reverse: `pon = (index - 16777216) >> 8`, `onu = (index - 16777216) & 0xFF`
- PON SFP DDM suffix: `.{ponIdx}.65535.65535`
- ONU DDM suffix: `.{onuIdx}.0.0`

## Security Rule
- Never walk `.1.3.6.1.4.1.50224.3.1.1` or `.1.3.6.1.4.1.50224.3.1.5` (only use exact `SNMP GET` on individual system scalars).

## Key OIDs
- Physical Ports: `1.3.6.1.4.1.50224.3.2.1.1.2` (`hsgqPortName`), `1.3.6.1.2.1.2.2.1.2` (`ifDescr`), `1.3.6.1.2.1.2.2.1.8` (`ifOperStatus`)
- EPON ONU Table (`1.3.6.1.4.1.50224.3.3.2.1.*`):
  - `.2` `hsgqEponOnuName`
  - `.7` `hsgqEponOnuMacAddress` (6-byte OCTET STRING)
  - `.8` `hsgqEponOnuOperStatus` (`1` = online/up, `2` = offline/down)
  - `.15` `hsgqEponOnuDistance` (meters)
  - `.16` `hsgqEponOnuLlid`
  - `.25` `hsgqEponOnuVendor`, `.26` `hsgqEponOnuModel`
- Optical DDM Table (`1.3.6.1.4.1.50224.3.3.3.1.*`, all scaled by `/ 100.0`):
  - `.4` Rx Power (0.01 dBm; valid `-6000 < raw < 0`)
  - `.5` Tx Power (0.01 dBm; valid `-5000 < raw < 5000`)
  - `.6` Bias Current (0.01 mA; valid `> 0`)
  - `.7` Supply Voltage (0.01 V → `raw * 10.0` mV; valid `0 < raw < 1000`)
  - `.8` Temperature (0.01 °C; valid `-4000 < raw < 12000`)

## Client Router MAC Lookup (Hybrid Mode)
- `BRIDGE-MIB` and `PON MAC Table` are not exposed over SNMP on `HSGQ-XE04R_IR_V3.2.0C_Rel`.
- In **SNMP-only mode**, `HSGQEPONDriver.fetch_mac_bindings()` returns `[]` cleanly (matching ONUs via `onu_mac` or `onu_name`).
- In **Hybrid mode** (when optional `web_username` / `web_password` are passed), `fetch_mac_bindings()` authenticates to `POST /userlogin?form=login` (`X-Token`) and queries the PON MAC Table endpoint.
