# Teams from the pod mapping

Who manages which leads can come from HR reporting lines (`hr`, as deployed) or from the pod
mapping (`pod`). The switch, the pod leaders and the preview live on the Admin page, section
**Teams and pods** (admins only); the Ops page has a read-only **Teams** card. The API is in
[../api.md](../api.md), "Who sees which lead" and "Teams and pods". The first rollout is in
[production-migration.md](production-migration.md).

## Set up the mapping (worker)

In the private `sources.json`:

- `tables.pod_mapping`: the mapping table. Without it nothing is read and teams stay on HR.
- `pod_mapping`: `pa_name` and `pod` (the two columns read), `managers_pod` (the pod whose members
  are looked at for leader suggestions; optional) and `no_leader_pods` (pods suggested as "No
  leader"; optional, at most 20). The shape, with invented names, is in
  `worker/private.example/sources.json`.

Worker settings (`worker/.env.example`):

| Setting | Default | Meaning |
|---|---|---|
| `HUB_POD_MAP_GUARD_RATIO` | 0.8 | a read with fewer names with a pod than this share of the last good read is held |
| `HUB_POD_MAP_GUARD_MIN` | 50 | the share check applies only once the last good read had at least this many |
| `HUB_POD_MAP_MAX_PODS` | 40 | a read with more pod labels than this is held (a shifted column) |

An empty read, a shrunken read, too many pods or a failed read keep the last good mapping; the run
still succeeds and the Admin section and Ops say so. The operator's `allow_shrink` flag accepts a
shrunken read once (never an empty one or one with too many pods).

## Decide the pods

Admin, Teams and pods, "Pods and their leaders": every pod in use with its suggestion. Press
**Decide** and choose a person (active, and a manager, leadership or admin in HR), "No leader"
(leadership and admin only; use it for the managers' pod and other leaderless pods) or "Not decided
yet". A pod named after a person is suggested with that person when exactly one active member of
the managers' pod has the label as a whole word of their name. Nothing is adopted without an admin.

In HR mode a decision changes nobody's access and never moves a lead. In pod mode it moves the
pod's leads at once (in batches, below).

A leader who becomes inactive in HR, or is no longer a manager, leadership or admin, leads nobody:
the pod's leads are then seen by their owners, leadership and admin until an admin decides again
(Ops warns).

## Flip

1. Decide every pod in use (the switch is blocked until then, and until a mapping has been read).
2. Read "If teams came from the pod mapping": leads that gain, lose or move manager, and the table
   of managers with their leads now and after. Read it with the business owner.
3. Press **Use the pod mapping for teams**, type the number of leads that change manager, confirm.
4. Leads move in batches of 5,000 with a progress line. Closing the tab is safe: the page continues
   when it is opened again, and otherwise the next facts run brings every lead it reads in step
   (its count `leads_team_repaired`), so it can take until the next facts run.
5. Pods on the leads list and the lead page follow at the next facts run.

Flip in a quiet hour after a facts run. The next morning check that the nightly access check
passed and Ops shows no "out of step".

## Roll back

- Behaviour: **Go back to HR reporting lines**, type the number, confirm. Managers return in
  batches as above; pods at the next facts run.
- Database: only on `hr` with every lead back in step. The down migration refuses while the switch
  is on `pod`, while any lead does not carry its HR manager ("finish the teams apply first": press
  **Apply now** on the Admin page, or wait for the next facts run), and for 30 minutes after an
  admin apply ran.

## When something says

| Message | Meaning | What to do |
|---|---|---|
| "A data refresh is writing now ..." (`sync_running`) | The facts run holds the teams lock for its whole write transaction (people, mapping, leads), not while it reads the sources: usually a few minutes. | Try again when the run ends. |
| "Another admin is changing teams right now ..." (`admin_busy`) | Another admin's team change, or this page in another tab, is running. | Try again in a moment. |
| "The numbers changed since this page loaded ..." (`preview_stale`) | A facts run or a decision changed the preview. | Read the new numbers, confirm again. |
| "N leads do not have their team's manager" with **Apply now** | Leads out of step with no apply under way. 0 is normal. | Apply now if you expected it (a stopped apply); otherwise report it. |
| "Teams are being applied: N leads left." | An admin apply ran in the last 30 minutes and has leads left. | Keep the page open, or wait for the next facts run. |
| The mapping "looked wrong" or "could not be read" | The last read was held or failed; the last good mapping is still used. | Check the sheet and the `sources.json` block; the worker log has the counts. |

A pod label renamed in the sheet makes a new, undecided pod: its members' leads lose their
manager (seen by owners, leadership and admin) until it is decided. Decide it.

"Match" under "Names in the mapping that match nobody" adds a manual owner alias: it places the
person in the mapping at the next facts run and also gives them the leads the CRM shows under that
name.
