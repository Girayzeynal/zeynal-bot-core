## Merkezi ajan ön denetimi
Base: 955300b9c752a7f8c30853f98187d28cabaff4ba

- adaptive_v2: AdaptiveWorker.tick; native history and candidate stages, called by ResearchCycle.once.
- player_shadow: readiness, fit_pair, capture_pair exist; serial cycle calls readiness, not an independent continuous trained player-serving process.
- current_assessment: CurrentAssessments.tick and refresh_fixture; actual separate candidate writes, not a pure critic.
- player_history: HistoricalPlayerReview.tick; read-only historical fit, not live availability.
- issue90: Research.tick and ObservedResearch; actual admission, fit, capture and paired metrics.
- collector: LiveDataAgent._native, _euro_task, nba_p0_history, nba_p0_rosters invoked by P0AutomaticSources and EuroLeagueForwardPlayers. Separate standalone run is not launched by staging ready().
- ResearchCycle already serializes current assessment, readiness, V2, readiness, issue90, player history.

Other protected writers: prematch, settlement, model renewal, rotation, market capture. Not migrated. This is central audit/cache orchestration, not global single-writer producer migration. Existing owners and quotas unchanged. Timeout discards late results and drains the thread; does not forcibly kill Python code. No new native or paid requests. The append-only directory has a 8192-cycle / 256 MiB limit; stops instead of deleting evidence. Live device acceptance and migration of all producer writes remain open.
