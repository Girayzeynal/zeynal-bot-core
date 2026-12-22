"""Atomic prediction-identity guard without changing the registered ledger protocol source."""
from copy import deepcopy
import json

import live_analysis_ledger as _ledger
from live_analysis_ledger import LiveAnalysisLedger


class IdentityGuardedLiveAnalysisLedger(LiveAnalysisLedger):
    """Production adapter that keeps identity conflict checks inside the ledger write lock."""

    def reconcile(self, catalog, *, trusted_sha256):
        # EUROLEAGUE_LIVE results go through the Europe-only writer, which selects
        # the native row by `identifier` and refuses to store an empty or
        # non-replayable source_fixture. Every other provider (ESPN/NBA) keeps the
        # registered LiveAnalysisLedger.reconcile unchanged.
        provider = _ledger.validate_catalog(catalog, trusted_sha256=trusted_sha256)["provider"]
        if provider == "EUROLEAGUE_LIVE":
            from hybrid_engine.europe_result_writer import reconcile_europe
            return reconcile_europe(self, catalog, trusted_sha256=trusted_sha256)
        return super().reconcile(catalog, trusted_sha256=trusted_sha256)

    def commit(self, payload):
        p = deepcopy(payload)
        created = False
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            now = int(_ledger.time.time())
            deadline = p.get("record_deadline_utc", p["fixture_start_utc"])
            if type(deadline) is not int or not now < deadline <= p["fixture_start_utc"]:
                raise ValueError("TIPOFF_BEFORE_ATOMIC_COMMIT")
            old = db.execute(
                "SELECT payload,sha256 FROM live_analysis_snapshots "
                "WHERE league=? AND fixture_id=? AND model_digest=?",
                (p["league"], p["fixture_id"], p["model_digest"]),
            ).fetchone()
            if old:
                archived = self._decode(
                    *old, expected=(p["league"], p["fixture_id"], p["model_digest"])
                )
                if (
                    p.get("prediction_identity") != archived.get("prediction_identity")
                    or p.get("v341_publication_status") != archived.get("v341_publication_status")
                ):
                    raise ValueError("LIVE_SNAPSHOT_IDENTITY_CONFLICT")
                p = archived
            else:
                p.update(created_at_utc=now, cutoff_utc=now)
                _ledger.validate_record(_ledger.LIVE_PREMATCH_PREDICTION, p, now)
                if now - min(pin["observed_at_utc"] for pin in p["input_clocks"]) > 300:
                    raise ValueError("SOURCE_STALE_BEFORE_COMMIT")
                text = json.dumps(p, sort_keys=True, allow_nan=False)
                db.execute(
                    "INSERT INTO live_analysis_snapshots VALUES(?,?,?,?,?,?)",
                    (p["league"], p["fixture_id"], p["model_digest"], now, text, _ledger.digest(p)),
                )
                if int(_ledger.time.time()) >= deadline:
                    raise ValueError("TIPOFF_DURING_ATOMIC_COMMIT")
                p = json.loads(text)
                created = True
        return self._confirm_commit(p), created
