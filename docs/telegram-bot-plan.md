# Telegram Bot & Multi-Group VLAN RBAC Architecture Plan

This document specifies the design of the **OLT Auto Telegram Bot** (`python-telegram-bot >= 22.5`), enabling ISP NOC admins and field/partner groups to query subscriber optical power from the local database with **strict per-group VLAN isolation** and **zero live OLT/MikroTik load** during normal Telegram queries.

---

## 1. Security & RBAC Model

### 1.1 Admin Chat (`settings.telegram_admin_chat_id`)
- **Full Privilege**: Bypasses all VLAN restrictions.
- **Admin-Only Commands**:
  - `/allow_group <chat_id> <vlan1,vlan2,...> [title]` — Authorize a Telegram group and bind its allowed VLAN IDs in `telegram_groups` + `group_allowed_vlans`.
  - `/remove_group <chat_id>` — Revoke/deactivate a group's access.
  - `/groups` — List all authorized groups and their allowed VLANs.
  - `/sync` — Trigger an immediate A-to-Z full sync (MikroTik PPPoE users + all active OLTs) and receive a `FullSyncReport` summary.
  - `/status` — Show DB counts (PPP users, OLTs, PON ports, ONUs, last sync timestamp).
  - `/olts` — List registered OLTs, their brand/technology, host, circuit state, and last sync time.
  - `/add_olt <name> <brand> <host> [snmp_port] [community]` — Register or update an OLT (validated against `list_supported_brands()`).
  - `/remove_olt <name_or_id>` — Remove a registered OLT by name or ID.
  - `/add_mikrotik <name> <host> <port> <username> <password> [ssl]` — Register or update a MikroTik RouterOS API endpoint (password is never echoed back).
  - `/remove_mikrotik <name_or_id>` — Remove a registered MikroTik router by name or ID.
  - `/mikrotiks` — List all registered MikroTik routers (`id`, `name`, `host:port`, `username`, `ssl`, `active`; passwords masked/omitted).

### 1.2 Authorized Groups (VLAN-Scoped RBAC)
- Every group is identified by its Telegram `chat_id` (`BigInteger`).
- Unauthorized or inactive groups are silently ignored (or politely declined if configured) without exposing any subscriber or OLT data.
- Each authorized group has a set of `allowed_vlans` (`set[int]`).
- **Strict Enforcement**:
  - When a group member queries one or multiple PPPoE usernames:
    1. Look up each username in the local DB (`ppp_users` -> `onus` / `mac_bindings` -> `optical_readings`).
    2. Resolve the user's VLAN (`mac_bindings.vlan_id`, falling back to `ppp_users.mikrotik_vlan_id`).
    3. If `vlan_id` is `None` or `vlan_id not in allowed_vlans`: return `status="unauthorized_vlan"` and display **"Unauthorized / Not your user"** — **never leak** MAC, PON port, ONU serial, or optical power.
    4. If the username is not in `ppp_users`: return `status="not_found"` ("User not found").
    5. If the username exists and VLAN is allowed, but no ONU MAC/binding matches: return `status="no_onu_match"` (with PPPoE online/IP status, noting ONU not yet matched).
    6. Otherwise: return `status="ok"` with the formatted optical power card.

---

## 2. A-to-Z Scheduled & Manual DB Sync Flow

Normal Telegram lookups **never** hit MikroTik or the OLT over the network. Instead, `SyncService.sync_all_full()` keeps the local database warm:

```text
[07:00 AM Cron / Admin /sync]
        │
        ├──▶ 1. MikroTikClient.afetch_all_pppoe_users()
        │         ├─ Single RouterOS API session
        │         ├─ /ppp/active (service=pppoe) -> online=True, caller-id MAC, address, uptime
        │         ├─ /ppp/secret -> offline users, last-caller-id / caller-id MAC
        │         └─ /interface/vlan (optional) -> interface -> mikrotik_vlan_id
        │         └─▶ upsert_ppp_users(session, records) -> `ppp_users` table
        │
        ├──▶ 2. For each active OLT (C-Data EPON, VSOL EPON, ...)
        │         ├─ fetch_pon_ports() -> `pon_ports`
        │         ├─ fetch_all_onus() -> `onus` + `optical_readings`
        │         └─ fetch_mac_bindings() -> `mac_bindings` (with OLT-learned `vlan_id`)
        │
        └──▶ 3. FullSyncReport -> Admin Telegram notification (via `on_sync_complete` callback)
```

---

## 3. Supported Query Formats (Single & Bulk)

### 3.1 Slash Commands
- `/power <username>` — Single user lookup
- `/laser <user1> <user2>` — Space-separated bulk lookup
- `/onu <user1>, <user2>` — Comma-separated bulk lookup
- Multiline bulk lookup after `/power`, `/laser`, or `/onu`

### 3.2 Natural Text in Authorized Groups
Any message containing `laser`, `power`, or `optical` (case-insensitive) triggers `parser.py`:
- `SHAFIQUL-KD laser`
- `laser SHAFIQUL-KD, AZIZUL-KS`
- Multiline list:
  ```text
  laser
  SHAFIQUL-KD
  AZIZUL-KS
  ```
- Bulk queries are capped at `settings.telegram_bulk_max_users` (default `20`) to keep Telegram responses fast and within message length limits.

---

## 4. BotFather Privacy Mode Note

> [!IMPORTANT]
> In Telegram groups, **BotFather Group Privacy is ON by default**, which prevents the bot from seeing natural-text messages like `SHAFIQUL-KD laser` (it would only see `/slash` commands and `@mentions`).
> To enable natural-text queries in groups, open `@BotFather` -> `/mybots` -> select your bot -> **Bot Settings** -> **Group Privacy** -> **Turn off**, then remove and re-add the bot to the group if already added.

---

## 5. Formatted Output Examples

### Single User Card (Allowed VLAN)
```text
🟢 <b>SHAFIQUL-KD</b> (Online)
• <b>OLT:</b> vsol-epon-01 | <b>PON:</b> EPON0/1 | <b>ONU:</b> #76
• <b>Rx / Tx:</b> <code>-19.55 dBm</code> / <code>2.10 dBm</code>
• <b>Temp / Volt / Bias:</b> 47.0 °C | 3.33 V | 15.0 mA
• <b>Distance:</b> 1,240 m | <b>VLAN:</b> 101
• <b>MAC:</b> <code>aa:bb:cc:dd:ee:01</code>
• <i>Last Synced: 2026-12-26 07:00 UTC</i>
```

### Signal Quality Badges
- 🟢 Good: `rx_power_dbm >= -25.0`
- 🟡 Warning: `-28.0 <= rx_power_dbm < -25.0`
- 🔴 Critical: `rx_power_dbm < -28.0`
- ⚫ Offline / No Signal: `oper_status != "up"` or `rx_power_dbm is None`

### Bulk Mixed Result Example
```text
🟢 <b>SHAFIQUL-KD</b> — <code>-19.55 dBm</code> (EPON0/1:76, VLAN 101)
🔒 <b>OTHER-VLAN-USER</b> — Unauthorized / Not your user
❓ <b>UNKNOWN-USER</b> — User not found
```
