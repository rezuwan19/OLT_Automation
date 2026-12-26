# Research Notes: MikroTik PPPoE + EPON OLT SNMP Automation

This document summarizes research findings across three areas:
1. Retrieving a client's MAC address via MikroTik RouterOS API from a PPPoE username or PPP address.
2. EPON OLT SNMP scraping and optical power (DOM/DDM Rx/Tx dBm) polling across **C-Data**, **VSOL**, and **BDCOM**.
3. Relevant open-source OLT/ISP automation projects, Python library patterns, and best practices for scheduled daily sync + on-demand sync without overloading the OLT control plane.

---

## 1. MikroTik RouterOS API: Retrieving Client MAC Address from PPPoE

### Key Mechanism: `/ppp/active` vs `/ppp/secret`
* **`/ppp/active` (Online Sessions):**
  * For active PPPoE connections, RouterOS dynamically exposes the client's MAC address in the **`caller-id`** property.
  * Note: For L2TP/PPTP connections, `caller-id` holds the client's IP address instead of a MAC address, so filtering by `service == "pppoe"` is recommended when strictly looking for MAC addresses.
  * Relevant attributes in `/ppp/active`:
    * `name`: PPPoE username
    * `caller-id`: Client MAC address (for PPPoE)
    * `address`: Assigned PPP IP address
    * `service`: Service type (e.g., `pppoe`)
* **`/ppp/secret` (Static Configuration):**
  * RouterOS `/ppp/secret` stores static user definitions (`name`, `remote-address`, `caller-id`).
  * `caller-id` in `/ppp/secret` is a **security restriction** (allowed MAC/IP), not a dynamic "last-caller-id" field. If a secret is not MAC-locked, `caller-id` is empty. Therefore, `/ppp/active` is the primary source for live MAC resolution; `/ppp/secret` can only serve as a fallback if MAC binding is configured on secrets.

### Querying by PPPoE Username or PPP Address (RouterOS API Protocol)
RouterOS API supports server-side filtering using query words (`?=attribute=value` for exact match, `?#attribute=value` for substring/wildcard match, and multiple `?` lines for logical AND):

* **By PPPoE username:**
  ```text
  /ppp/active/print
  ?=name=<pppoe_username>
  ```
* **By assigned PPP IP address:**
  ```text
  /ppp/active/print
  ?=address=<ppp_ip_address>
  ```
* **By MAC address (`caller-id`):**
  ```text
  /ppp/active/print
  ?=caller-id=<mac_address>
  ```

### Python Patterns (`routeros-api` and `librouteros`)
* **`routeros-api` (`RouterOsApiPool`):**
  ```python
  import routeros_api

  connection = routeros_api.RouterOsApiPool(
      address="192.168.88.1",
      username="admin",
      password="password",
      plaintext_login=True,
  )
  api = connection.get_api()
  ppp_active = api.get_resource("/ppp/active")

  # Query by username or address (returns list of dicts)
  by_user = ppp_active.get(name="my_username", service="pppoe")
  by_ip = ppp_active.get(address="192.168.10.50", service="pppoe")
  # Each dict has "caller-id" containing the client MAC address

  connection.disconnect()
  ```
* **`librouteros` (generator-based):**
  ```python
  from librouteros import connect

  api = connect(username="admin", password="password", host="192.168.88.1")
  ppp_active = api.path("ppp", "active")
  for user in ppp_active:
      if user.get("service") == "pppoe":
          print(user.get("name"), user.get("caller-id"), user.get("address"))
  ```

---

## 2. EPON OLT SNMP Scraping & Optical Power (DOM/DDM Rx/Tx dBm)

EPON OLTs expose proprietary enterprise MIBs alongside standard `IF-MIB` and `BRIDGE-MIB`. **Important:** Exact OID branches and index formats vary across firmware versions and OEM builds, so an initial `snmpwalk` against the target hardware is essential to confirm exact table indices and scaling divisors.

### A. C-Data (FD11xx / FD12xx / FD16xx)
C-Data OLTs typically fall under two enterprise OID roots depending on firmware/OEM variant:
1. **C-Data Native Enterprise OID:** `1.3.6.1.4.1.34592` (`CDATA-COMMON-SMI`, `CDATA-EPON-MIB`, `CDATA-GPON-MIB`, `FD-OLT-MIB`, `FD-ONU-MIB`, `FD-SYSTEM-MIB`).
   * **ONU Auth / MAC Table (`FD-SYSTEM-MIB`):**
     * `1.3.6.1.4.1.34592.1.3.1.6` (`onuAuth`), including `onuAuthMacCfgTable` (`1.3.6.1.4.1.34592.1.3.1.6.3`) for registered/authorized ONU MAC addresses.
   * **GPON Optical Info Table (`CDATA-GPON-MIB`):**
     * `1.3.6.1.4.1.34592.1.5.1.1.2.18.6.1` (`gponOnuOpticalInfoTable`), indexed by `[DeviceId].[CardId].[PortId].[OnuId]`:
       * `.1`: Voltage (`gponOnuOpticalVoltage`)
       * `.2`: Tx Power (`gponOnuOpticalTxPower`)
       * `.4`: Rx Power (`gponOnuOpticalRxPower`)
       * `.5` / `.3`: Laser Bias Current (`gponOnuOpticalLaserBiasCurrent`)
       * `.6`: Temperature (`gponOnuOpticalTemperature`)
2. **NSCRTV / OEM EPON OID Variant:** `1.3.6.1.4.1.17409` (`NSCRTV-FTTX-EPON-MIB`).
   * `1.3.6.1.4.1.17409.2.3` (`eponTree`), with `onuObjects` under `1.3.6.1.4.1.17409.2.3.4`.
   * Optical transceiver diagnosis nodes under `1.3.6.1.4.1.17409...50` (Temperature), `...51` (Voltage), `...52` (Tx Power), `...53` (Rx Power).
* **Scaling:** Typically integer values in `0.1 dBm` (divide by `10`, e.g., `-325` → `-32.5 dBm`) or string values depending on firmware.

### B. VSOL (V1600 Series)
VSOL OLTs use either the VSOL enterprise root (`1.3.6.1.4.1.37950`) or the BDCOM/CTC-style enterprise root (`1.3.6.1.4.1.3320`) / NSCRTV (`1.3.6.1.4.1.17409`) depending on model and firmware:
1. **VSOL Enterprise Root (`1.3.6.1.4.1.37950`):**
   * **Optical Info Table (`gOnuOpticalInfoTable`):** `1.3.6.1.4.1.37950.1.1.6.1.1.3`
     * **ONU Rx Power (`gOnuOpticalInfoRxPwr`):** `1.3.6.1.4.1.37950.1.1.6.1.1.3.1.7` (often returned as an Octet String in dBm like `"-21.08"`, or scaled integer; indexed by `[PON-Port].[ONU-ID]`).
   * **ONU Auth / Serial Table (`gOnuAuthInfoAuthInfo`):** `1.3.6.1.4.1.37950.1.1.6.1.1.2.1.5` (indexed by `[PON-Port].[ONU-ID]`).
2. **CTC / `3320` Root (`1.3.6.1.4.1.3320`):**
   * **ONU Rx Optical Power:** `1.3.6.1.4.1.3320.101.108.1.3` (indexed by `[PON_Port].[ONU_ID]` or LLID).
   * **EPON LLID / MAC Lookup Tables:** `1.3.6.1.4.1.3320.101.9`.

### C. BDCOM (EPON OLT)
BDCOM EPON OLTs use enterprise root `1.3.6.1.4.1.3320` and index ONUs using internal **LLID `ifIndex`** values:
* **ONU Optical Power:**
  * **ONU Rx Power:** `1.3.6.1.4.1.3320.101.10.5.1.5` (unit: `0.1 dBm`, divide by `10`, e.g., `-255` → `-25.5 dBm`; append ONU `ifIndex`).
  * **ONU Tx Power:** `1.3.6.1.4.1.3320.101.10.5.1.6` (unit: `0.1 dBm`, divide by `10`; append ONU `ifIndex`).
* **OLT PON Port Rx Power:**
  * `1.3.6.1.4.1.3320.101.108.1.3` (unit: `0.1 dBm`, divide by `10`; append port `ifIndex`).
* **Mapping `ifIndex` and MAC Addresses:**
  * `IF-MIB::ifDescr` (`1.3.6.1.2.1.2.2.1.2`) maps `ifIndex` to port names such as `epON0/1:1`.
  * `1.3.6.1.4.1.3320.101.9.2.1` (`llidMacSearchIfIndex`) for MAC-to-LLID mapping on supported firmware.

### D. Standard Bridge MIBs for Learned MACs (Cross-Vendor)
When querying MAC addresses learned behind an ONU/PON port across C-Data, VSOL, and BDCOM, standard Bridge/Q-Bridge MIBs are often more consistent across firmware versions than proprietary MAC tables:
* `BRIDGE-MIB::dot1dTpFdbAddress` (`1.3.6.1.2.1.17.4.3.1.1`) and `dot1dTpFdbPort` (`1.3.6.1.2.1.17.4.3.1.2`)
* `Q-BRIDGE-MIB::dot1qTpFdbPort` (`1.3.6.1.2.1.17.7.1.2.2.1.2`) — OID suffix encodes `[VLAN].[MAC_in_decimal]`, value is the bridge port / `ifIndex`.

---

## 3. Open-Source Projects, Python Patterns & Sync Best Practices

### Relevant Open-Source Projects & References
* **LibreNMS (`/mibs/cdata`, OS YAML `sensors: dbm:`):**
  * Includes native C-Data MIBs (`CDATA-EPON-MIB`, `FD-OLT-MIB`, `FD-ONU-MIB`, `FD-SYSTEM-MIB`) and YAML-driven `sensors.dbm` definitions with `divisor: 10` or `100` for integer-scaled dBm values.
  * Optimizes OLT polling by disabling unused discovery/poller modules (e.g., OSPF, BGP, storage), tuning `max_repeaters`, and using distributed pollers with Redis to avoid poller overruns.
* **SmartOLT Architecture:**
  * Separates **event-driven state** (Webhooks/SSE for ONU offline, LOS, power failure) from **periodic reconciliation sync** (bulk API calls for CRM/billing).
  * Explicitly warns against polling "all ONU statuses/signals" via tight cron loops because it spikes OLT control-plane CPU.
* **Community SNMP OLT Collectors (GitHub):**
  * Projects like `Cepat-Kilat-Teknologi/snmp-olt-zte` (and multi-vendor forks) demonstrate the pattern of **SNMP collector → Redis cache → REST API (FastAPI/Flask) / Prometheus exporter**.
  * Community gists/scripts for C-Data and VSOL commonly map vendor OIDs in config dictionaries/CSVs and translate raw integers into dBm.
  * Oxidized / Netmiko / Telnet models (`BDCOM-OLT-cfg-backup`, VSOL Oxidized models) are commonly used as CLI fallbacks when SNMP lacks a specific table.

### Python Library Patterns (`easysnmp` vs `pysnmp`)
* **`easysnmp`:** Cython wrapper around Net-SNMP C library. Much faster and lower memory footprint than pure Python; ideal for bulk-walking large OLT tables (`bulk_walk` / `get_bulk`).
* **`pysnmp`:** Pure Python (`pysnmp.hlapi.asyncio`). Avoids C-library/Windows build issues and supports `asyncio` concurrency across multiple OLTs, though slower per-packet on huge walks.
* **SNMP Bulk Tuning:** Always prefer `GETBULK` (`non_repeaters=0`, `max_repetitions=25–50`) over per-ONU `GET` loops during full/daily syncs to minimize round-trips without causing UDP packet fragmentation.

### Best Practices: Scheduled Daily Sync + On-Demand Sync Without Overloading the OLT
OLT SNMP agents run on the management **control-plane CPU** (not data-plane ASICs). Concurrent or frequent full-table walks can cause high CPU, dropped management packets (SSH/Telnet/DHCP relay), or lockups.

1. **Per-OLT Concurrency Limit (Semaphore):**
   * Limit active SNMP sessions per OLT chassis to **1–2 concurrent operations** using a semaphore/lock, queuing any additional requests.
2. **Singleflight (Request Collapsing):**
   * If multiple users or workers request the same OLT/ONU sync simultaneously, collapse them into a single in-flight SNMP operation and share the result.
3. **Cache-Aside with TTL + Stale-While-Revalidate:**
   * Serve routine reads from a local DB/Redis cache populated by the **scheduled daily sync** (with randomized jitter across OLTs so all OLTs aren't walked at the exact same second).
   * For **on-demand sync** (e.g., technician troubleshooting a single subscriber):
     * **Scope narrowly:** Perform a targeted **SNMP `GET`** on the specific ONU's `ifIndex` / `[Port].[OnuId]` OIDs (Rx/Tx power, status) rather than walking the entire OLT table.
     * **Rate-limit / Cooldown:** Enforce a per-ONU or per-OLT cooldown (e.g., if synced within the last `N` seconds, return cached data instead of hitting the OLT again).
4. **Circuit Breaker & Backoff:**
   * If an OLT times out or responds slowly, trip a circuit breaker to temporarily stop polling that OLT and serve cached data with a stale/degraded indicator, allowing the OLT control plane to recover.
