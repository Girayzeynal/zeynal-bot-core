"""Bounded continuation of the original overtime archive admission rules.

No new source requests, persistent cache, model changes or partial cohort fits.
Only one frozen as-of inventory is processed at a time.
"""
import time

from core.team_identity import digest
from historical_research import historical_rows
from hybrid_engine.adaptive_data import native_catalog
from hybrid_engine.data import STRICT,available_at,regulation
from hybrid_engine.overtime_research import POLICY


class OvertimeArchiveContinuation:
    def __init__(self,store,league,year,cutoff):
        self.store=store;self.league=league;self.year=year;self.cutoff=cutoff
        self.refs=tuple(sorted(store.references(league,year),key=digest))
        if len(self.refs)>2048:raise ValueError('ADAPTIVE_FEED_BUDGET')
        self.members=digest(self.refs)
        self.position=0;self.receipts=0
        self.earliest={};self.identity={};self.conflicts=set()

    def advance(self,*,seconds=5.,maximum=8):
        deadline=time.monotonic()+seconds;done=0
        while self.position<len(self.refs) and done<maximum and time.monotonic()<deadline:
            ref=self.refs[self.position]
            receipt=self.store.read_source(ref)
            if receipt['ingested_at_utc']<=self.cutoff:
                catalog=native_catalog(receipt,self.league,self.year)
                if digest(catalog['payload']['fixtures'])!=ref['fixtures_sha256']:
                    raise ValueError('OVERTIME_NATIVE_CATALOG_PIN')
                for versions in historical_rows([(catalog,catalog['sha256'])]):
                    for row in versions:
                        if row['league'].upper()!=self.league or row['season']!=f'{self.year}/{self.year+1}':
                            raise ValueError('OVERTIME_ARCHIVE_SCOPE_CONFLICT')
                        if not row['fixture_start_utc']<available_at(row,STRICT)<=self.cutoff or regulation(row) is None:continue
                        key=row['fixture_id']
                        sig=(row['fixture_start_utc'],row['home_team_id'],row['away_team_id'],
                            digest(row['periods']),tuple(row['final_scores']))
                        if key in self.identity and self.identity[key]!=sig:
                            self.conflicts.add(key);continue
                        self.identity[key]=sig
                        if key not in self.earliest or (available_at(row,STRICT),row['source_catalog_sha256'])<(
                            available_at(self.earliest[key],STRICT),self.earliest[key]['source_catalog_sha256']):
                            self.earliest[key]=row
                        if len(self.earliest)>POLICY['maximum_games']:raise ValueError('OVERTIME_COHORT_BUDGET')
                self.receipts+=1
            self.position+=1;done+=1
        if self.position<len(self.refs):return None
        # Do not publish a partial cohort if membership changed mid-scan.
        if digest(tuple(sorted(self.store.references(self.league,self.year),key=digest)))!=self.members:
            raise ValueError('OVERTIME_ARCHIVE_INVENTORY_CHANGED')
        return [[row] for key,row in sorted(self.earliest.items()) if key not in self.conflicts]
