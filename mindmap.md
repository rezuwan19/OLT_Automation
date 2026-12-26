# OLT Auto — System Architecture & Design Mindmap

Multi-brand OLT & MikroTik PPPoE automation platform, starting with **C-Data EPON** (`NSCRTV-FTTX-EPON-MIB` + `NSCRTV-PON-TREE-EXT-MIB`) and extensible to **VSOL**, **BDCOM**, and **C-Data GPON**.

---

## 1. System Mindmap

```mermaid
mindmap
  root((OLT Auto Platform))
    MikroTik Integration
      RouterOS API
      /ppp/active lookup
      Filter service=pppoe
      Query by username or IP
      Extract caller-id MAC
      /ppp/secret fallback
    Multi-Brand OLT Drivers
      BaseOLTDriver Interface
      C-Data EPON Driver
        SNMP GETBULK Scraper
        Telnet CLI Fallback
        EponDeviceIndex Bit-Packing
      Future Drivers
        VSOL EPON
        BDCOM EPON
        C-Data GPON
    Sync & Scheduling
      APScheduler Daily 07:00 AM
      Manual Sync Now API/CLI
      Per-OLT Semaphore
      Singleflight Collapsing
      Circuit Breaker & Cooldown
    Local Database
      OLT & PON Port Inventory
      ONU Inventory & Status
      MAC-to-ONU Bindings
      Optical Power Readings
      PPP Users Cache
      Telegram Groups & VLANs
      Sync Job Audit Log
    Telegram Bot & RBAC
      Admin Chat Commands
      Group VLAN Isolation
      Single & Bulk Query Parser
      HTML Signal Cards
      DB-First Zero-OLT-Load Lookup
    Targeted Optical Lookup
      Input: PPPoE User / IP / MAC
      Resolve MAC via MikroTik
      Resolve PON Port & ONU ID
      Targeted SNMP GET Only
      Return Single ONU Power
```

---

## 2. Core Workflows (Sequence Diagrams)

### 2.1 Daily 07:00 AM & Manual "Sync Now" Full OLT Scrape

```mermaid
sequenceDiagram
    autonumber
    participant Trigger as Scheduler (07:00 AM) / Operator ("Sync Now")
    participant SyncSvc as SyncService (Semaphore + Singleflight)
    participant Driver as CdataEponDriver (SNMP / Telnet)
    participant OLT as C-Data EPON OLT
    participant DB as Local Database

    Trigger->>SyncSvc: trigger_full_sync(olt_id, source="cron"|"manual")
    SyncSvc->>SyncSvc: Check singleflight & acquire per-OLT semaphore (limit=1)
    SyncSvc->>DB: Create sync_jobs row (status="running")

    Note over SyncSvc,OLT: 1. Scrape OLT PON Ports & SFP Optical Info
    SyncSvc->>Driver: fetch_pon_ports()
    Driver->>OLT: SNMP GETBULK ponPortInfoTable (1.3.6.1.4.1.17409.2.3.3.1)
    Driver->>OLT: SNMP GETBULK ponPortOpticalTransmissionPropertyTable (1.3.6.1.4.1.17409.2.3.3.5)
    OLT-->>Driver: PON port status, up ONU count, Vcc/Bias/Tx/Rx (centi-units)
    Driver-->>SyncSvc: Normalized PonPort records

    Note over SyncSvc,OLT: 2. Scrape All ONUs, Status, Distance, Serial & Optical DDM
    SyncSvc->>Driver: fetch_all_onus()
    Driver->>OLT: SNMP GETBULK onuInfoTable (1.3.6.1.4.1.17409.2.3.4.1)
    Driver->>OLT: SNMP GETBULK onuPonPortOpticalTransmissionPropertyTable (1.3.6.1.4.1.17409.2.3.4.2)
    Driver->>OLT: SNMP GETBULK ponPortOpticalRxPowerTable (1.3.6.1.4.1.17409.2.3.3.6)
    OLT-->>Driver: ONU MAC, status, distance, LLID, SN, Rx/Tx/Bias/Volt/Temp
    Note over Driver,OLT: Fallback to Telnet CLI if SNMP times out or table missing

    Note over SyncSvc,OLT: 3. Scrape Learned Client MACs Behind ONUs
    SyncSvc->>Driver: fetch_mac_bindings()
    Driver->>OLT: SNMP GETBULK onuMacAddressTable (1.3.6.1.4.1.34592.1.3.100.12.2.1)
    Driver->>OLT: SNMP GETBULK uniLearnedMacAddrTable (1.3.6.1.4.1.34592.1.3.100.13.1)
    OLT-->>Driver: Learned MAC + VLAN -> EponDeviceIndex
    Driver-->>SyncSvc: Normalized ONU + MAC binding records

    SyncSvc->>DB: Upsert pon_ports, onus, onu_mac_bindings & insert optical_readings
    SyncSvc->>DB: Update sync_jobs row (status="success", counts)
    SyncSvc-->>Trigger: Return SyncSummary
```

### 2.2 Targeted ONU Optical Power Lookup (PPP -> MAC -> PON/ONU -> Single-ONU Power)

```mermaid
sequenceDiagram
    autonumber
    participant Client as API / CLI / Technician
    participant LookupSvc as LookupService
    participant MT as MikroTikClient (RouterOS API)
    participant DB as Local Database
    participant Driver as CdataEponDriver
    participant OLT as C-Data EPON OLT

    Client->>LookupSvc: lookup_optical_power(pppoe_user | ppp_ip | mac)

    alt Input is PPPoE username or PPP IP
        LookupSvc->>MT: GET /ppp/active (service="pppoe", name|address)
        MT-->>LookupSvc: caller-id (Client MAC Address)
    end

    LookupSvc->>DB: Find ONU by MAC (onu_mac_bindings or onus.onu_mac)
    alt MAC not in local DB cache
        LookupSvc->>Driver: resolve_mac_live(mac)
        Driver->>OLT: Walk/Query onuMacAddressTable / uniLearnedMacAddrTable
        OLT-->>Driver: EponDeviceIndex
        Driver-->>LookupSvc: (olt_id, card, pon_port, onu_id, device_index)
    end

    LookupSvc->>LookupSvc: Check per-ONU cooldown & singleflight
    alt Within cooldown window
        LookupSvc->>DB: Read latest optical_readings for target ONU
        LookupSvc-->>Client: Return cached target ONU optical power
    else Cooldown expired (live targeted read)
        Note over Driver,OLT: Targeted SNMP GET (NO full table walk)
        LookupSvc->>Driver: fetch_onu_optical_power(device_index)
        Driver->>OLT: SNMP GET 1.3.6.1.4.1.17409.2.3.4.2.1.4..8.{device_index}.0.1
        Driver->>OLT: SNMP GET 1.3.6.1.4.1.17409.2.3.3.6.1.2.{device_index}
        Driver->>OLT: SNMP GET 1.3.6.1.4.1.17409.2.3.4.1.1.8 & .28.{device_index}
        OLT-->>Driver: Target ONU Rx/Tx dBm, Bias, Volt, Temp, OLT Rx dBm, Status, SN
        Driver-->>LookupSvc: TargetOnuOpticalResult
        LookupSvc->>DB: Persist fresh optical_readings row
        LookupSvc-->>Client: Return ONLY target ONU's optical power & PON/SN info
    end
```

---

## 3. Database Schema (ER Diagram)

```mermaid
erDiagram
    MIKROTIK_ROUTERS {
        int id PK
        string name
        string host
        int api_port
        string username
        string password_enc
        bool use_ssl
        bool is_active
        datetime created_at
    }

    OLTS {
        int id PK
        string name
        string brand "cdata | vsol | bdcom"
        string technology "epon | gpon"
        string host
        int snmp_port
        string snmp_community_ro
        string snmp_version "v2c | v3"
        int telnet_port
        string telnet_username
        string telnet_password_enc
        bool is_active
        datetime last_sync_at
        string circuit_state "closed | open"
    }

    PON_PORTS {
        int id PK
        int olt_id FK
        int card_index
        int port_index
        string port_name
        string port_type "ge-epon | tenge-epon | gpon"
        string admin_status
        string oper_status
        int max_onu_support
        int up_onu_count
        float tx_power_dbm
        float rx_power_dbm
        float bias_ma
        float vcc_mv
        datetime updated_at
    }

    ONUS {
        int id PK
        int olt_id FK
        int pon_port_id FK
        bigint device_index "Packed EponDeviceIndex"
        int card_index
        int pon_index
        int onu_num
        string onu_mac
        string onu_sn
        int llid_id
        string name
        string model_id
        string vendor_id
        string oper_status "up | down | testing"
        int distance_m
        string offline_reason
        datetime updated_at
    }

    ONU_MAC_BINDINGS {
        int id PK
        int olt_id FK
        int onu_id FK
        string learned_mac
        int vlan_id
        int uni_port
        string source "onu_mac_table | uni_learned | bridge_mib"
        datetime last_seen_at
    }

    OPTICAL_READINGS {
        int id PK
        int onu_id FK
        float rx_power_dbm
        float tx_power_dbm
        float olt_rx_power_dbm
        float bias_ma
        float voltage_mv
        float temperature_c
        string source "full_sync | targeted_get"
        datetime recorded_at
    }

    SYNC_JOBS {
        int id PK
        int olt_id FK
        string trigger_source "cron_0700 | manual"
        string status "running | success | failed"
        int ports_synced
        int onus_synced
        int macs_synced
        string error_message
        datetime started_at
        datetime finished_at
    }

    PPP_USERS {
        int id PK
        string username UK
        string mac_address
        string ip_address
        string service
        string interface_name
        int mikrotik_vlan_id
        bool online
        string uptime
        string source
        datetime last_synced_at
    }

    TELEGRAM_GROUPS {
        int id PK
        bigint chat_id UK
        string title
        bool is_active
        datetime created_at
        datetime updated_at
    }

    GROUP_ALLOWED_VLANS {
        int id PK
        int group_id FK
        int vlan_id
    }

    OLTS ||--o{ PON_PORTS : "has"
    OLTS ||--o{ ONUS : "manages"
    OLTS ||--o{ SYNC_JOBS : "logs"
    PON_PORTS ||--o{ ONUS : "hosts"
    ONUS ||--o{ ONU_MAC_BINDINGS : "learns"
    ONUS ||--o{ OPTICAL_READINGS : "records"
    TELEGRAM_GROUPS ||--o{ GROUP_ALLOWED_VLANS : "allows"
```

---

## 4. C-Data EPON OID & Index Quick Reference

* **`EponDeviceIndex` Packing:** `device_index = (olt_device << 24) | (olt_card << 16) | (pon_port << 8) | onu_num`
* **ONU Inventory & Status (`onuInfoTable`, `1.3.6.1.4.1.17409.2.3.4.1.1`):**
  * `.7` `onuMacAddress` (ONU PON MAC)
  * `.8` `onuOperationStatus` (`up(1)`, `down(2)`, `testing(3)`)
  * `.15` `onuTestDistance` (`Meter`)
  * `.16` `onuLlidId` (LLID)
  * `.28` `onuSn` (Serial Number)
* **ONU DDM/DOM (`onuPonPortOpticalTransmissionPropertyTable`, `1.3.6.1.4.1.17409.2.3.4.2.1`, index `{DeviceIndex, CardIndex=0, PortIndex=1}`):**
  * `.4` `onuReceivedOpticalPower` (`centi-dBm` -> `/ 100.0`)
  * `.5` `onuTramsmittedOpticalPower` (`centi-dBm` -> `/ 100.0`)
  * `.6` `onuBiasCurrent` (`centi-mA` -> `/ 100.0`)
  * `.7` `onuWorkingVoltage` (`centi-mV` -> `/ 100.0`)
  * `.8` `onuWorkingTemperature` (`Centi-degree centigrade` -> `/ 100.0`)
* **OLT PON Port Optical & Per-ONU Upstream Rx:**
  * `ponPortOpticalTransmissionPropertyTable` (`1.3.6.1.4.1.17409.2.3.3.5.1`): `.4` `ponOpVcc`, `.5` `ponOpBias`, `.6` `ponOpTxPower`, `.7` `ponOpRxPower`
  * `ponPortOpticalRxPowerTable` (`1.3.6.1.4.1.17409.2.3.3.6.1.2.{DeviceIndex}`): `ponOpRxPowerOfOnu` (`centi-dBm` -> `/ 100.0`)
* **MAC-to-ONU Lookup Tables (`NSCRTV-PON-TREE-EXT-MIB`):**
  * `onuMacAddressTable` (`1.3.6.1.4.1.34592.1.3.100.12.2.1`): `{MacAddress, VlanId}` -> `onuMacAddrDeviceIndex` (`.3`)
  * `uniLearnedMacAddrTable` (`1.3.6.1.4.1.34592.1.3.100.13.1`): `{DeviceIndex, CardIndex, PortIndex, Seq}` -> `uniLearnedMacAddr` (`.5`)

---

## 5. Phased Build Plan

| Phase | Scope | Key Deliverables |
| :--- | :--- | :--- |
| **Phase 1: Core Infrastructure & DB** | Project config, SQLAlchemy models, DB session/migrations, FastAPI skeleton | `config.py`, `db/models.py`, `db/session.py`, `main.py`, health endpoint |
| **Phase 2: MikroTik PPP -> MAC Resolver** | RouterOS API client for active PPPoE session lookup by username or IP | `mikrotik/client.py` querying `/ppp/active` (`service=pppoe`, `caller-id`), unit tests with mocked RouterOS responses |
| **Phase 3: C-Data EPON Driver & Full Sync** | `BaseOLTDriver`, `CdataEponDriver` (SNMP `GETBULK` + Telnet CLI fallback), `SyncService` with semaphore/singleflight/circuit-breaker, 07:00 AM cron + manual `Sync Now` | `drivers/base.py`, `drivers/cdata_epon.py`, `services/sync_service.py`, `services/scheduler.py`, `POST /api/v1/sync/now` |
| **Phase 4: Targeted Optical Power Lookup** | End-to-end `PPP/IP/MAC -> PON port + ONU serial -> targeted SNMP GET` returning only target ONU optical power with cooldown & singleflight | `services/lookup_service.py`, `GET /api/v1/lookup/optical`, `GET /api/v1/onus`, `GET /api/v1/ports` |
| **Phase 5: Multi-Brand & GPON Expansion** | Implement `VsolEponDriver` (`37950`/`3320`), `BdcomEponDriver` (`3320`), and `CdataGponDriver` (`17409.2.8` / `34592.1.5`) behind `DriverRegistry`; add dashboard UI | `drivers/vsol_epon.py`, `drivers/bdcom_epon.py`, `drivers/cdata_gpon.py`, web UI / CLI |
