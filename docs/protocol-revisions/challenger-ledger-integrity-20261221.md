# Challenger protocol repository-side revision — 2026-12-21

## Authorization and scope

The repository-side fingerprint update was explicitly approved by the project owner in the ChatGPT conversation on 2026-12-21.

This record is a repository change-control note. It is **not** an independent cryptographic signature, a copy of the private phone plan, or evidence that a private plan file was re-registered on a phone.

## Fingerprint transition

- Previous phone-reported fingerprint: `1e8f24a665a8b34a2ca22c37e408591ae8547b12788fe70c7150079b43249317`
- Revised repository-side fingerprint: `e8c47af5f0da0b79f6f1d603c2400cdae06dbd1372e6a8b2fa7fb8fc2d583149`
- Original user-reported registration epoch retained in the regression fixture: `1794926907`
- Protocol format and policy: unchanged.
- Source-pin inventory: unchanged (27 files).
- Source-pin change: only `../live_analysis_ledger.py` changed in the pinned set; the ledger integrity implementation now checks the SQLite index identity against the decoded payload identity and validates the native source-fixture digest.

The revised fingerprint is calculated from the existing protocol metadata and current 27-file source pins. It does not imply any change to the model, calibration policy, candidate selection, or production activation status.

## Related regression corrections

The two native-result tests now assert the observed validation outcomes:
- Empty source on the NBA opt-in path remains fail-closed as `REPORT_NATIVE_FINAL_REQUIRED`.
- A non-empty source with an unmatched provider identity fails earlier as `provider_id_conflict`.

## Safety boundary

No `main` merge, Fly deployment, production SQLite mutation, archive mutation, model/sampler change, or production activation is part of this revision. CI must pass before any further promotion decision.
