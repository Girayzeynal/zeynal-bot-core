"""Read the exact predecessor EuroLeague player policy separately.
No old record is copied, rewritten, retimed, or admitted to a new cohort.
"""
from copy import copy
from hybrid_engine.data import local_path
from hybrid_engine.euroleague_forward_players import EuroLeagueForwardPlayers
from hybrid_engine.runtime_reports import REPORT_ERRORS,failure

PREVIOUS_POLICY='c11940193b8171a24f3816e88ae6bfaee2e933648dc65cd506f1aaf3ad786632'

class PolicyHistoryEuroLeagueForwardPlayers(EuroLeagueForwardPlayers):
    def report(self,*,probability=False):
        active=super().report(probability=probability)
        if self.policy==PREVIOUS_POLICY:return active
        try:
            root=local_path(self.root/'protocols'/PREVIOUS_POLICY)
            if not root.exists():
                active['previous_policy_archive']=dict(policy_sha256=PREVIOUS_POLICY,status='NOT_PRESENT')
                return active
            prior=copy(self)
            prior.policy=PREVIOUS_POLICY;prior.protocol=root
            prior.records=local_path(root/'records');prior.assets=local_path(root/'assets')
            if not prior.records.is_dir() or not prior.assets.is_dir():
                raise ValueError('EURO_PREVIOUS_POLICY_ARCHIVE_INCOMPLETE')
            if len(list(prior.records.glob('*.json')))>2048:
                raise ValueError('EURO_FORWARD_RECORD_BUDGET')
            historical=EuroLeagueForwardPlayers.report(prior,probability=False)
            active['previous_policy_archive']=dict(
                policy_sha256=PREVIOUS_POLICY,status='VERIFIED_SEPARATE_RESEARCH_ARCHIVE',
                registered_candidates=historical['registered_candidates'],
                paired=historical['paired'],last_candidates=historical['last_candidates'],
                automatic_promotion=False,combined_with_active=False)
        except REPORT_ERRORS as exc:
            active['previous_policy_archive']=dict(policy_sha256=PREVIOUS_POLICY,
                status='ARCHIVE_REFUSED',reason=failure(exc),combined_with_active=False)
        return active
