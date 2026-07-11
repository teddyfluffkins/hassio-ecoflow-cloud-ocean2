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

7. **Update 2026-07-10 (later the same day):** ~8 further captures across a
   100% -> 99% SoC transition were compared, and none of them contain a field
   that behaves like a stable, slowly-decreasing percentage - everything
   present in `cmd_func=254, cmd_id=39` either tracks the now-confirmed
   power fields or fluctuates too much between captures a few seconds apart
   to plausibly be SoC (which shouldn't move faster than ~1%/several
   minutes). Working theory: `bpSoc` is not part of this message type at
   all, and arrives via a different `(cmd_func, cmd_id)` pair that this
   integration previously discarded outright. `_prepare_data` now generically
   decodes *every* message type it sees (not just 254/39) and records it
   under the diagnostic sensor's `other_message_types_seen` attribute so
   this can be investigated without needing raw MQTT frame captures again.
8. **Update 2026-07-10 (SoC found):** the catch-all above paid off
   immediately - `(cmd_func=254, cmd_id=46)` turned out to be a completely
   separate, much richer BMS/battery-pack report, containing its own pack
   serial number, cell voltages, temperatures, capacity counters, and (at
   nested path `f5.f2`) an integer that matched the app's displayed SoC
   (99%) exactly. Corroborated by a cluster of nearby fields
   (`f5.f38`/`f55`/`f57`/`f58` all ~99.43, `f5.f60`/`f61` ~99.9) that look
   like alternate BMS-internal SoC estimation methods converging on
   roughly the same value - strong circumstantial support, though only a
   single SoC value has been directly observed so far (not yet re-confirmed
   against a second, different value). Promoted to a real sensor. Other
   fields in the same payload are promising but still unconfirmed leads for
   later:
   - `f5.f16` - a string, looks like a battery pack serial number
     (different from the main system's serial)
   - `f5.f6` / `f5.f7` / `f5.f69` - integers ~3370-3390, plausibly cell
     voltages in mV (fits LFP chemistry nicely)
   - `f5.f21`-`f5.f25` - integers ~26-39, plausibly temperature sensors (°C)
   - `f5.f28` / `f5.f29` - ~314000 / ~313855, plausibly full/remaining pack
     capacity in mAh (their near-equality lines up with SoC being ~99%,
     i.e. nearly full)
9. **Update 2026-07-10 (charging sign CONFIRMED):** a capture during active
   charging gave:

   ```
   portal:  Solar 2.5 kW   Home 0.44 kW   Grid 0 kW   Battery 2.06 kW (charging), SoC 48%
   raw:     group_87.f1=441   group_87.f4=2060
   ```

   Energy balance again checks out (441 + 2060 = 2501 ≈ 2.5 kW Solar), and
   `group_87.f4` is now **positive** while charging - combined with the
   earlier discharging sample (negative), the sign convention is fully
   confirmed: negative = discharging, positive = charging.

   The same capture's `254_46.f5.f2` read 50 against the app's 48% - a
   small (~2%) gap, most likely explained by capture-timing skew (SoC moves
   noticeably faster while charging at ~2 kW than in the earlier
   idle-at-100% samples, so a minute or two between the screenshot and the
   telemetry dump would easily account for it) rather than the field
   mapping being wrong. Still counts as reasonable secondary support, not
   yet a fully independent confirmation - see "Help wanted" below.

   Bonus find in this same capture: a `(cmd_func=53, cmd_id=113)` message
   turned up, completely unrelated to the `cmd_func=254` family - a device
   manifest listing every connected module's serial number (matches both
   the main system SN and the `254_46` battery pack SN seen earlier, plus
   five more serials for other modules/sub-devices not yet identified).
   Not used for anything yet, but a promising lead for a future
   "identify all connected hardware" diagnostic.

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
  power is signed and fully confirmed both ways: negative = discharging,
  positive = charging.
- **OCEAN 2 Battery SoC** *(enabled by default)* - found 2026-07-10 in a
  separate BMS/battery-pack report, `(cmd_func=254, cmd_id=46)`, path
  `f5.f2`. Matched the app's displayed SoC exactly in the first sample
  (99%); a second sample during active charging was close but not exact
  (50 vs. app's 48%), most likely capture-timing skew rather than a wrong
  field - see "Help wanted" below for how to fully nail this down.
- **OCEAN 2 Raw Telemetry (Diagnostic)** - always available. State is the
  message sequence number; attributes contain the fully generic decode of
  the latest `cmd_func=254, cmd_id=39` payload (`raw_decoded`), plus
  `cmd_func`/`cmd_id`/`enc_type`, plus `other_message_types_seen` - a dict of
  every distinct `(cmd_func, cmd_id)` pair observed on the wire (keyed as
  `"<cmd_func>_<cmd_id>"`, accumulates over time), each with its own generic
  decode. Use this to correlate raw field numbers against the EcoFlow app
  while the remaining unknowns get pinned down - and specifically to check
  whether SoC is hiding in a message type outside 254/39.
- **Experimental Power (field 7.N / 87.6, unconfirmed)** *(disabled by
  default)* - the sibling "group 7" block (still fully unconfirmed - likely
  mirrors group 87 but offset by conversion losses) plus `group_87.f6`,
  which remains unexplained after two data points.
- **Status** - standard quota/online status sensor.

### Help wanted

Three things remain open:

1. **Pin down the small SoC gap.** The second sample read 50 (`254_46.f5.f2`)
   against the app's 48%. If you can capture the screenshot and the
   `raw_decoded`/`other_message_types_seen` attribute dump at *exactly* the
   same moment (rather than a minute or two apart), and the gap disappears,
   that confirms it was just timing skew. If a similarly-timed gap persists,
   the field mapping may need a second look.
2. **Battery pack capacity.** `254_46`'s `f5.f28`/`f5.f29` (~314000/313839)
   look like full/remaining capacity in mAh, and `f5.f16` looks like a pack
   serial number, but neither is confirmed yet - compare the ratio of those
   two fields against the app's SoC/capacity display at a moment where SoC
   is clearly not ~100%, to help confirm (or rule out) that reading.
3. **Grid power, `group_87.f6`, and `group_7`.** Every capture so far has
   read Grid as 0 W (the observed system runs with zero-feed-in/export
   blocking, so once the battery is full, excess solar gets curtailed
   rather than exported - Grid staying at 0 is expected, not a capture
   gap). If your system ever imports from or exports to the grid, that's
   the moment to capture - compare the "OCEAN 2 Raw Telemetry" sensor's
   `raw_decoded` attribute against a dashboard screenshot taken at the same
   moment, and open an issue/PR with what you find. Same capture would also
   help explain `group_87.f6` (still equals `group_87.f3` in every sample
   so far) and the sibling `group_7` block (still fully unconfirmed).
