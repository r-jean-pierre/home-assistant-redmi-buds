# Changelog

## 0.1.6 — 2026-12-30

- Fix immediate retries from the Refresh button so they report the result of
  the new Bluetooth read.
- Keep manual setup available when Bluetooth discovery returns a malformed
  response, and log discovery failure types without exposing raw details.
- Clarify HACS and manual update instructions.
- Document the observed low-latency behavior after closing the charging case.
- Expand regression tests for Bluetooth transport, protocol decoding and
  Home Assistant behavior.

## 0.1.5 — 2026-12-24

- Correct the Refresh button icon and device classification in Home Assistant.
- Translate action errors into English and French, including guidance when a
  setting change cannot be confirmed.
- Translate known read-only long-press actions reported by the earbuds.
- Correct image references and document how to distinguish multiple pairs.
- Migrate recent compatibility testing to the official Home Assistant test
  harness for 2026.12.3 while retaining the 2026.1.0 test environment.

## 0.1.4 — 2026-11-28

- Keep the last available readings when a settings change is rejected.
- Keep manual setup inputs after an error. Reconfiguration changes only the
  RFCOMM channel and saves it after a successful connection.
- Report a serial number containing only padding as unknown.
- Distinguish Bluetooth send timeouts from other connection errors.
- Validate the Bluetooth address and RFCOMM channel before connecting.

## 0.1.3 — 2026-11-08

- Lower the minimum Home Assistant version to 2026.1.0 and test it alongside
  the recent Home Assistant test environment.

## 0.1.2 — 2026-10-29

- Remove the duplicate read-only long-press sensors. View and change long-press
  actions through the configuration selects.
- Remove the retired sensor entries automatically when the integration loads.
  Dashboards and automations using those sensors must use the corresponding
  select entities instead.

## 0.1.1 — 2026-10-28

- Report failed readback after an accepted write as an unconfirmed write,
  including rejected read requests. Preserve unconfirmed-write errors when
  the write acknowledgement is lost.
- Document observed battery reporting in 10-percentage-point steps.

## 0.1.0 — 2026-10-19

- UI setup with paired-device selection and manual address entry.
- Battery levels and charging status for both earphones and the case.
- Low latency, audio balance and individual gesture settings.
- Manual or periodic refresh with the last successful read timestamp.
- Firmware version, model reference and serial number.
- English and French translations, diagnostics and automated tests.
