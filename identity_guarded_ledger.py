"""Atomic prediction-identity guard without changing the registered ledger protocol source."""
from contextlib import contextmanager
from copy import copy, deepcopy
import json
import logging

import live_analysis_ledger as _ledger
from live_analysis_ledger import LiveAnalysisLedger

LOG = logging.getLogger(__name__)


class IdentityGuardedLiveAnalysisLedger(LiveAnalysisLedger):
    """Production adapter that keeps identity conflict checks inside the ledger write lock."""

    last_europe_refusals = ()
    _fixture_scope = None

    @contextmanager
    def connect(self):
        """Registered connection; for a scoped copy, snapshots are limited to the scope.

        The temporary view exists only in this connection and hides no write rule: the
        registered writers run unchanged, but read (and hash) only forecasts of fixtures
        their catalog can settle instead of the whole archive.
        """
        with super().connect() as db:
            if self._fixture_scope is not None:
                db.execute("PRAGMA temp_store=MEMORY")
                db.execute("CREATE TEMP TABLE reconcile_scope(fixture_id TEXT PRIMARY KEY)")
                db.executemany("INSERT INTO reconcile_scope VALUES(?)", [(f,) for f in self._fixture_scope])
                db.commit()                      # temp schema only; the caller opens its own transaction
                db.execute("CREATE TEMP VIEW live_analysis_snapshots AS SELECT * FROM main.live_analysis_snapshots "
                           "WHERE fixture_id IN (SELECT fixture_id FROM reconcile_scope)")
            yield db

    def _scoped(self, validated):
        scoped = copy(self)
        scoped._fixture_scope = sorted({g["canonical_id"] for g in validated["fixtures"] if g["completed"]})
        return scoped

    def reconcile(self, catalog, *, trusted_sha256):
        # EUROLEAGUE_LIVE results go through the Europe-only writer, which selects
        # the native row by `identifier` and refuses (per fixture, logged) an empty
        # or non-replayable source_fixture. Every other provider (ESPN/NBA) keeps
        # the registered LiveAnalysisLedger.reconcile unchanged. Both run on a copy
        # scoped to the catalog's completed fixtures: /analyze calls this once per
        # history game, and decoding the whole archive each time grew with every seal.
        validated = _ledger.validate_catalog(catalog, trusted_sha256=trusted_sha256)
        if validated["provider"] != "EUROLEAGUE_LIVE":
            scoped = self._scoped(validated)
            if not scoped._fixture_scope:
                return 0
            return LiveAnalysisLedger.reconcile(scoped, catalog, trusted_sha256=trusted_sha256)
        from hybrid_engine.europe_result_writer import reconcile_validated
        refusals = []
        inserted = reconcile_validated(self._scoped(validated), validated, trusted_sha256=trusted_sha256, refusals=refusals)
        self.last_europe_refusals = tuple(refusals)
        for item in refusals:
            LOG.warning("EUROPE_RESULT_NOT_WRITTEN league=%s fixture=%s reason=%s",
                        item["league"], item["fixture_id"], item["reason"])
        return inserted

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
