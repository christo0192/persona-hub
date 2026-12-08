-- Down for 20261211001800_prune_seen: drops worker.prune_seen(integer). Rows it already deleted
-- stay deleted; nothing else changes.

set role hub_api;

drop function worker.prune_seen(integer);

reset role;
