## OCEAN 2 / OCEAN 2 Plus (EXPERIMENTAL)

**Status: experimental / help wanted.** This is a brand-new EcoFlow product
line (three-phase and single-phase home battery storage, announced
March/April 2026) that is not covered by EcoFlow's Developer API and is not
part of the same account/app family as DELTA/RIVER/PowerStream/PowerOcean.
Support here is based on packet-capturing the official EcoFlow web portal
(https://user-portal.ecoflow.com) rather than on any official documentation,
so treat all sensor values as unverified until confirmed against your own
system.

Do not confuse this with **PowerOcean** (`devices/public/powerocean.py`),
which is a different, older EcoFlow product.

### How this was reverse engineered

1. The portal's browser dashboard talks to the standard EcoFlow MQTT broker
   (`mqtt-e.ecoflow.com:8084`) over MQTT-over-WebSocket - the exact same
   broker and topic scheme (`/app/device/property/{deviceSn}`) used by every
   other EcoFlow device in this project.
2. Messages use the same `Header` / `SendHeaderMsg` protobuf envelope as
   every other device (identical field numbers to e.g. `Wave3Header` in
   `wave3.proto`).
3. Live telemetry arrives as `cmd_func = 254` (the "extended command set"
   marker), `cmd_id = 39`.
4. `Header.pdata` is only obfuscated when `Header.enc_type == 1`, using a
   single repeating-byte XOR keyed by `seq & 0xFF` - not AES, no secret key.
   This is the exact same scheme already used by this project's own
   `smart_meter.py` (`message.pdata = bytes([byte ^ (message.seq % 256) for
   byte in message.pdata])`), which gives good independent confidence that
   this is right.
5. What's *not* confirmed: the exact protobuf schema of the decoded `pdata`
   itself (which field number means `bpSoc`, `sysGridPwr`, etc). The portal's
   own React code clearly destructures an object with fields named
   `emsState`, `sysEnergyStreamReport` (containing `mpptPwr`, `sysLoadPwr`,
   `sysGridPwr`, `bpPwr`, `bpSoc`, `pvInvPwr`), `edevHpUiReport`,
   `edevListReport`, `edevHrParamReport`, `edevEnergyLists` - but the
   compiled protobuf reader that maps wire field numbers to those names
   lives in a part of the minified bundle that hasn't been located yet.
6. **Update 2026-07-10:** three of those fields are now confirmed. A capture
   taken at a moment where the battery briefly discharged to cover a
   shortfall between solar production and home load (so Solar/Home were no
   longer coincidentally equal) gave:

   ```
   portal:  Solar 562 W   Home 725 W   Grid 0 W   Battery 163 W (discharging), SoC 100%
   raw:     group_87.f1=725   group_87.f3=562   group_87.f4=-163   group_87.f6=562
   ```

   The energy balance closes exactly (562 + 163 == 725), which is real
   confirmation, not just a plausible order-of-magnitude match:
   - `group_87.f1` = **Home/system load power** (`sysLoadPwr`)
   - `group_87.f3` = **Solar/PV power** (`pvInvPwr`)
   - `group_87.f4` = **Battery power** (`bpPwr`) - negative appears to mean
     discharging (only discharging observed directly so far; the charging
     sign is inferred by analogy with every other EcoFlow device in this
     project, not yet directly confirmed)
   - `group_87.f6` is still unexplained - it happened to equal `f3` again in
     this capture, same as in the two original fully-degenerate ones.

See `custom_components/ecoflow_cloud/devices/internal/ocean2_protocol.py` for
the full technical write-up. That module embeds a self-test using two real
captured frames that validates the envelope/XOR handling - run it with
`python3 -m custom_components.ecoflow_cloud.devices.internal.ocean2_protocol`.
(The 2026-07-10 correlation above came from a dashboard/attribute screenshot
comparison rather than a raw copied MQTT frame, so it isn't embedded in the
self-test - only the sensor semantics changed, not the parsing logic.)

### Known limitation: partial/incremental updates

Like most EcoFlow devices, unchanged fields are simply omitted from a given
MQTT message (normal proto3 behaviour) rather than being resent every time.
A single message is therefore a partial update, not a full snapshot - the
portal itself explicitly merges incoming partial updates into a persisted
state object. This integration currently exposes whatever was in the
*latest* message as-is (via `EcoflowDataHolder`'s usual param merging); it
does not yet replicate the portal's full stateful merge logic.

### Sensors

- **OCEAN 2 Home Load Power**, **OCEAN 2 Solar Power**, **OCEAN 2 Battery
  Power** *(enabled by default)* - confirmed 2026-07-10, see above. Battery
  power is signed; negative has been directly observed to mean discharging.
  Charging sign is inferred, not yet directly confirmed - please report back
  if your battery ever reads negative while charging.
- **OCEAN 2 Raw Telemetry (Diagnostic)** - always available. State is the
  message sequence number; attributes contain the fully generic decode of
  the latest `cmd_func=254, cmd_id=39` payload (`raw_decoded`), plus
  `cmd_func`/`cmd_id`/`enc_type`. Use this to correlate raw field numbers
  against the EcoFlow app while the remaining unknowns get pinned down.
- **Experimental Power (field 7.N / 87.6, unconfirmed)** *(disabled by
  default)* - the sibling "group 7" block (still fully unconfirmed - likely
  mirrors group 87 but offset by conversion losses) plus `group_87.f6`,
  which remains unexplained after two data points.
- **Status** - standard quota/online status sensor.

### Help wanted

Two things remain open:

1. **Grid power and SoC.** Every capture so far has read Grid as 0 W (the
   observed system runs with zero-feed-in/export blocking, so once the
   battery is full, excess solar gets curtailed rather than exported - Grid
   staying at 0 is expected, not a capture gap). If your system ever imports
   from or exports to the grid, or you can catch a moment where SoC is
   changing, that capture is exactly what's needed to locate those two
   fields. Capture a few MQTT frames (browser devtools -> Network -> the
   `mqtt` WebSocket connection -> right-click a message -> copy/save) or just
   compare the "OCEAN 2 Raw Telemetry" sensor's `raw_decoded` attribute
   against a dashboard screenshot taken at the same moment, and open an
   issue/PR with what you find.
2. **`group_87.f6`, `group_7`, and the charging-side battery sign.** Same
   approach - a capture while charging (Battery power should read positive
   if the inferred sign convention holds) would confirm the last open
   question about the three sensors already shipped, and any capture where
   `group_87.f6` finally diverges from `group_87.f3` would help explain what
   it actually is.
