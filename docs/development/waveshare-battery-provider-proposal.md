# Waveshare UPS HAT (E) battery provider: design proposal

25 December 2026 · Claude · For Codex's review · **Proposal only. No code is changed.**

Fork only. Not for upstream submission. No board has been bought and nothing here has run on
hardware. The register facts come from Waveshare's published register manual
(`docs.waveshare.com/UPS-HAT-E-Tutorials-Register`); whether that manual matches shipping firmware
is one of the questions sent to Waveshare on 25 December 2026 (AYRLOFT PR #15).

## 1. Goal and non-goals

Add `--battery waveshare-e` beside the existing `geekworm` and `mock` providers, with the same
user-visible behaviour: percentage, plugged-in state, warnings at 20% and 10%, session logging,
and a clean power-off before the cells are empty.

Not in scope: changing the Geekworm provider, changing existing `power_status` keys, any use of the
board's watchdog, and anything that depends on answers Waveshare has not yet given.

## 2. What the board offers

I2C address 0x2D. Multi-byte values are low byte first.

| Register | Content | Use |
| --- | --- | --- |
| 0x00 | ID, default 0x0A | Presence check |
| 0x01 | Writing 0x55 cuts power to the Pi about 30 s later, once | Shutdown, section 6 |
| 0x02 | Bit 7 charging, bit 6 fast charge, bit 5 input powered, bits 2-0 charge state (standby, trickle, constant current, constant voltage, waiting, full, timeout) | External power and charge state |
| 0x03 | Bit 1 BQ4050 responding, bit 0 IP2368 responding | Telemetry validity, section 4 |
| 0x10-0x15 | Input voltage (mV), current (mA), power (mW) | Charger adequacy |
| 0x20-0x21 | Pack voltage (mV) | Display, sanity |
| 0x22-0x23 | Battery current (mA), signed; positive is charging | Charging truth, section 5 |
| 0x24-0x25 | Remaining percentage | Primary level |
| 0x26-0x2B | Remaining capacity (mAh), minutes to empty, minutes to full | Optional display |
| 0x30-0x37 | Four battery voltages (mV) | Imbalance and low-cell checks |
| 0x40 | Bit 0 auto-start on power (default on), bit 1 watchdog (default off) | Not written by this proposal |
| 0x50 | Software version | Logged once |

What it does **not** offer, on the published map: any fault or protection status, any temperature,
and any way to stop charging. Temperature-based charge inhibit, which the Geekworm board allows
through GPIO16, cannot be done in software here. It rests on the BQ4050's own configuration, which
is unconfirmed.

## 3. Shape of the change

```
src/openflight/power/providers/waveshare_e.py   new: WaveshareUpsHatEReader
src/openflight/power/models.py                  additive optional fields
src/openflight/power/factory.py                 new enum value; skip the Linux reader for it
src/openflight/power/service.py                 state mapping uses the new fields when present
scripts/battery/battery_guard.py                new: provider-aware guard (section 6)
tests/test_power_waveshare_e.py                 new, against a fake bus
docs/build/battery-waveshare.md                 operator guide, after hardware exists
```

- **No kernel driver.** The Geekworm path prefers Linux's `power_supply` devices. Nothing binds to
  this board, so the factory goes straight to the I2C reader for `waveshare-e`. It must not fall
  through to `LinuxPowerReader`, which could pick up some unrelated supply.
- **One bus transaction per poll.** Read 0x02-0x03, 0x10-0x15, 0x20-0x2B and 0x30-0x37 as block
  reads so a sample is taken at one moment.
- **Additive model.** `PowerSample` and `PowerStatus` gain optional fields, all `None` for other
  providers: `battery_current_ma`, `cell_voltages_v`, `charge_state`, `input_power_w`,
  `minutes_to_empty`, `warnings` (a list of short codes). Existing keys keep their names, types and
  meaning, and a test asserts the Geekworm and mock payloads are unchanged.

## 4. Telemetry failure handling

The existing rule is right and stays: a read failure never stops shot capture. What changes is
that "cannot read" must not be mistaken for "fine".

**A sample is valid only if all of these hold.** Otherwise the reader raises and the monitor
publishes `unavailable` with the reason.

| Check | Reason code |
| --- | --- |
| The bus read completes | `bus_error` |
| ID register reads 0x0A | `wrong_device` |
| Register 0x03 bit 1 is set (BQ4050 responding) | `gauge_not_responding` |
| Percentage is 0 to 100 | `percent_out_of_range` |
| Pack voltage is 10.0 to 17.2 V | `pack_voltage_implausible` |
| Each cell voltage is 2.0 to 4.4 V | `cell_voltage_implausible` |
| The four cell voltages sum to the pack voltage within 0.3 V | `cells_do_not_sum` |

If bit 0 of 0x03 is clear (charger chip not responding) the battery values are still used, the
input values are reported as unknown, and `charger_not_responding` is added to `warnings`.

**Escalation.** One failed read is noise. A sustained failure is a fault the player must see:

| Condition | Behaviour |
| --- | --- |
| 1 to 5 failed polls (up to 25 s) | Keep the last good status, marked stale; no banner |
| More than 5 failed polls | `unavailable`, red indicator, as today |
| Unavailable for 2 minutes, and the last good sample was on battery | Persistent, non-dismissible warning: battery level unknown |
| Unavailable for 10 minutes, and the last good sample was on battery at 20% or below | The guard powers off (section 6) |
| Unavailable, and the last good sample showed external power | Warning only. Never power off a unit that was last seen plugged in |

The last row and the one above it are a deliberate change from the Geekworm guard, which never
acts on missing readings. They are proposed for this provider only. The thresholds are
placeholders for Codex and Amey to set.

Software is the second line of defence in every row. The first is the BQ4050 cutting the pack off
by itself, which this design assumes exists and which is not yet confirmed.

## 5. Charging-state management

The board reports three things that can disagree: whether input power is present, what the charger
thinks it is doing, and which way current is actually flowing. The provider reports all three and
trusts the current.

| Input powered (0x02 bit 5) | Battery current | Charge state | Reported as |
| --- | --- | --- | --- |
| No | Negative | any | On battery; `low` and `critical` by percentage as today |
| Yes | Positive | trickle, constant current, constant voltage | Plugged in, charging |
| Yes | About zero (within ±50 mA) | full or standby | Plugged in, full |
| Yes | **Negative**, for 60 s or more | any | **Plugged in, not keeping up.** Warning `charger_insufficient`; `low` and `critical` thresholds apply as if on battery |
| Yes | any | timeout | Plugged in; warning `charge_timeout` |
| No | Positive | any | Contradiction: treat as `unavailable`, reason `state_contradiction` |

- **"Plugged in" no longer means "safe".** Today `_state_for` returns `plugged_in` whenever
  external power is present. Waveshare's own FAQ says a weak charger can leave the battery falling
  while plugged in. With this provider, warnings and the guard follow the direction of current.
- **Cell checks, on every valid sample.** Spread between highest and lowest cell above 0.10 V:
  warning `cell_imbalance`. Any cell at or below 3.20 V: `critical`, whatever the percentage says.
  Any cell at or above 4.25 V while charging: warning `cell_overvoltage`, logged prominently,
  because software cannot stop the charge. These numbers are placeholders until Waveshare states
  its protection thresholds.
- **Nothing is written to the board in normal operation.** Auto-start and watchdog are left at
  their defaults. Whether auto-start can be turned off so the unit stays off while charging is a
  question pending with Waveshare; if the answer is yes it becomes a set-up step, not runtime
  behaviour.

## 6. Shutdown sequencing

The existing guard is a shell script that reads kernel `power_supply` files, which this board does
not provide. Proposed: a small Python guard that uses the same reader class as the application, so
the two cannot disagree, installed as its own systemd service and independent of OpenFlight.

**Trigger.** On battery by the section 5 definition, and any of: percentage at or below 10; lowest
cell at or below 3.20 V; or the 10-minute stale rule in section 4. Three consecutive readings 20 s
apart, as today.

**Sequence.**

1. Publish a final `power_status` with state `critical` and `warnings: ["shutting_down"]`, so the
   screen and the session log record why.
2. Stop OpenFlight and wait up to 15 s, as the existing guard does. The session log is closed by
   its normal shutdown path.
3. `sync`.
4. Write 0x55 to register 0x01. The board will cut power about 30 s later.
5. Immediately `systemctl poweroff`.

**Why this order.** Once step 4 is written the cut cannot be cancelled, so everything that needs
time comes first, and only the operating system's own halt runs inside the 30 s. If step 4 fails,
step 5 still runs: the Pi halts and the board keeps supplying its idle draw, which is the same
outcome as a guard with no board support, and is logged.

**Not done.** If external power appears between the trigger and step 4, the guard aborts and
resets its count. The guard never writes 0x01 while input power is present, because whether the
board then restarts the Pi by itself depends on the auto-start answer.

**To verify on hardware before relying on it.** That 30 s is enough for a halt under load; what the
board does if the Pi is still running at 30 s; and that the cut really removes power, so the cells
are not drained by a halted Pi.

## 7. Tests

All against a fake bus, with no hardware:

- Each validity check in section 4 fails closed with its reason code.
- Every row of the section 5 table, including the 60 s rule and the contradiction.
- Stale handling: 5 failures keep the last status; the sixth publishes `unavailable`; the 2- and
  10-minute rules fire only from an on-battery last sample.
- Guard sequence order, asserted by recording calls; abort when power returns; behaviour when the
  0x01 write fails.
- Signed current decoding at the boundaries; byte order.
- Geekworm and mock `power_status` payloads byte-identical to today.
- The factory never returns `LinuxPowerReader` for `waveshare-e`.

A scenario-player fixture set for `power_status` (charging, full, charger insufficient, imbalance,
stale, shutdown) would let the AYRLOFT application be tested the same way as shot events.

## 8. Depends on Waveshare's answers

| Question sent | Effect on this design |
| --- | --- |
| Does the register map match shipping firmware? | Everything in section 2 |
| Which BQ4050 protections are enabled, and at what thresholds? | Sets the cell thresholds in section 5 below the hardware limits; decides whether software may be the second line or must be treated as the only one |
| Is cell balancing enabled? | Whether `cell_imbalance` is an expected transient or a fault |
| Are thermistors fitted? | Whether an added temperature sensor in the cell bay is required |
| Does auto-start off persist, and does the unit stay off while charging? | Charging-while-off behaviour; the abort rule in section 6 |
| External momentary button? | Whether a clean shutdown can be started from the case |

## 9. Decisions for Codex and Amey

1. Is powering off on stale telemetry (section 4, 10-minute rule) acceptable for this provider? It
   trades a rare unnecessary shutdown for not running blind toward empty.
2. Should the section 5 rule, that a plugged-in unit which is discharging is treated as on battery,
   also apply to the Geekworm provider? It would need battery current, which that board does not
   report.
3. A Python guard for this provider only, or replace the shell guard for both?
4. Additive optional fields on `power_status`, or a nested `battery_detail` block, in the style of
   the event-contract proposal?
