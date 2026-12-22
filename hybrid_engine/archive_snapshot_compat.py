"""Read-only compatibility lookup for immutable archived snapshots across code revisions."""


def get_latest_verified(ledger, league, fixture_id, *, model_version, prediction_engine):
    """Return the newest uniquely committed matching-model snapshot without mutation."""
    # Lightweight test doubles and alternate ledger adapters may expose only get().
    # Without the SQLite read interface we cannot verify cross-digest receipts;
    # fail closed instead of raising or attaching an unverified archived snapshot.
    connect = getattr(ledger, "connect", None)
    decode = getattr(ledger, "_decode", None)
    if not callable(connect) or not callable(decode):
        return None
    with connect() as db:
        rows=db.execute('''
            SELECT s.payload,s.sha256,s.model_digest,s.created_utc,r.snapshot_sha256,r.completed_utc
            FROM live_analysis_snapshots s
            LEFT JOIN live_analysis_commit_receipts r
              ON r.league=s.league AND r.fixture_id=s.fixture_id
             AND r.model_digest=s.model_digest
            WHERE s.league=? AND s.fixture_id=?
            ORDER BY s.created_utc DESC,s.model_digest ASC
            LIMIT 2
        ''',(league,fixture_id)).fetchall()
    if not rows:
        return None
    row=rows[0]
    if len(rows)>1 and rows[1][3]==row[3]:
        raise ValueError('ARCHIVED_SNAPSHOT_VERSION_AMBIGUOUS')
    raw,pin,index_digest,index_created,receipt_pin,completed=row
    payload=ledger._decode(raw,pin,expected=(league,fixture_id,index_digest))
    deadline=payload.get('record_deadline_utc',payload['fixture_start_utc'])
    if (type(index_created) is not int or payload.get('created_at_utc')!=index_created or
            receipt_pin!=pin or type(completed) is not int or
            not payload['created_at_utc']<=completed<deadline):
        raise ValueError('ARCHIVED_SNAPSHOT_COMMIT_RECEIPT_INVALID')
    if payload.get('model_version')!=model_version:
        raise ValueError('ARCHIVED_MODEL_VERSION_CONFLICT')
    identity=payload.get('prediction_identity')
    if identity is not None and identity.get('prediction_engine')!=prediction_engine:
        raise ValueError('ARCHIVED_PREDICTION_ENGINE_CONFLICT')
    return payload
