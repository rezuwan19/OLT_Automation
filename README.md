# OLT Auto

Multi-brand OLT & MikroTik PPPoE automation system, starting with **C-Data EPON OLT** (`NSCRTV-FTTX-EPON-MIB` + `NSCRTV-PON-TREE-EXT-MIB`) and designed for clean extension to **VSOL**, **BDCOM**, and **C-Data GPON**.

## Core Capabilities

1. **MikroTik API PPP -> MAC Lookup**: Resolves a subscriber's active MAC address (`caller-id`) from `/ppp/active` (`service=pppoe`) by PPPoE username or PPP IP address.
2. **Full OLT Scrape to Local DB**: Performs bulk SNMP (`GETBULK`) scraping (with Telnet CLI fallback) of all OLT PON optical ports, ONUs (status, distance, LLID, serial, DDM/DOM), and learned MAC bindings into a local database.
3. **Daily 7:00 AM Sync + Manual "Sync Now"**: Scheduled daily synchronization at `07:00` via APScheduler plus an on-demand `Sync Now` API trigger, protected by per-OLT semaphores, singleflight request collapsing, and a circuit breaker.
4. **Targeted ONU Optical Power Lookup**: Given a PPPoE username, PPP IP, or MAC address, resolves the owning `(OLT, PON port, ONU ID, Serial)` and executes a targeted SNMP `GET` for **only that target ONU's** optical power (Rx/Tx dBm, bias, voltage, temperature, OLT Rx dBm).

## Documentation

- [Architecture Mindmap, Diagrams & Phased Build Plan](file:///d:/0000000000000000000000/olt_auto/mindmap.md)
- [C-Data EPON MIB Reference](file:///d:/0000000000000000000000/olt_auto/docs/cdata-epon-mib-reference.md)
- [Research Notes (MikroTik, C-Data/VSOL/BDCOM, Polling Best Practices)](file:///d:/0000000000000000000000/olt_auto/docs/research-notes.md)

## Quick Start

1. **Create a virtual environment & install dependencies**

   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   pip install -e ".[dev]"
   # Or: pip install -r requirements.txt
   ```

2. **Configure environment variables**

   ```powershell
   Copy-Item .env.example .env
   # Edit .env with your MikroTik RouterOS API, OLT SNMP/Telnet, and DB settings
   ```

3. **Run the API & Scheduler**

   ```powershell
   uvicorn olt_auto.main:app --reload --host 0.0.0.0 --port 8000
   ```

4. **Trigger a Manual Sync or Optical Lookup** (once implemented in Phases 3–4)

   - `POST /api/v1/sync/now` — Trigger an immediate full OLT scrape
   - `GET /api/v1/lookup/optical?pppoe_user=...` or `?mac=...` — Get target ONU optical power

## Project Structure

```text
olt_auto/
├── docs/                     # MIB references & protocol research
├── src/olt_auto/
│   ├── api/                  # FastAPI routes
│   ├── db/                   # SQLAlchemy models & session management
│   ├── drivers/              # Multi-brand OLT drivers (BaseOLTDriver, CdataEponDriver, ...)
│   ├── mikrotik/             # RouterOS API PPP -> MAC client
│   ├── services/             # SyncService, LookupService, APScheduler
│   ├── config.py             # Pydantic settings (.env)
│   └── main.py               # Application entrypoint
├── tests/                    # Unit & integration tests
├── .env.example
├── mindmap.md
├── pyproject.toml
└── requirements.txt
```
