"""Indexed, read-only view of an existing current-assessment protocol.

Do not change the hash-pinned producer just to repair the Telegram reader.
Reuse exactly its registry, policy validation and joint-path verification.
"""
from core.team_identity import digest
from hybrid_engine.assessment_selection import UNBOUND
from hybrid_engine.current_assessment import CurrentAssessments


class IndexedMarketReader(CurrentAssessments):
    def __init__(self, existing, reference=UNBOUND):
        self.root=existing.root
        self.registry=existing.registry
        self.worker=existing.worker
        self.study=existing.study
        self.last_report=None
        self.reference=reference

    def latest(self, context):
        if self.reference is UNBOUND:
            return self.latest_display(context)
        if self.reference is None:
            return None
        plan=self.plan()
        version=self.reference.version
        protocol, _, slot=version.partition(':')
        if protocol!=plan['sha256'] or not slot.isascii() or not slot.isdigit():
            raise ValueError('CURRENT_MARKET_ASSESSMENT_PROTOCOL_MISMATCH')
        row=self.registry.for_version(context['fixture_id'],version)
        if not row or digest(row['payload'])!=self.reference.sha256:
            raise ValueError('CURRENT_MARKET_ASSESSMENT_REFERENCE_MISMATCH')
        record=row['payload']
        self._verify_context_pin(context,record)
        self.registry.validate_assets(record)
        return record

    def bound_market_context(self, context, reference):
        return IndexedMarketReader(self, reference).available_market_context(context)
