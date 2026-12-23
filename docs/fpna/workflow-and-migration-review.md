# Review of changes made outside RC4

## Workflow engine (`app/modules/workflows/service.py`, `choices.py`)
* `choices.py`: seven new subject types (`fpna_budget`, `fpna_adjustment`, `fpna_revenue`, `fpna_facility`,
  `fpna_debt_event`, `fpna_match`, `fpna_closure`), added to `PLANNING_SUBJECTS`. The approval constraints were
  extended by migration 0125.
* `service.py` `submit()`: for planning subjects the "one open request per subject" refusal is skipped, because a
  returned record must be resubmittable and a closure can have a reopen request beside its close request.
  Duplicate active decisions are still prevented: a decision is taken on a binding to one record **and version**
  (`bound_request`/`decide_bound`), the record version moves on every transition, so a second request for the same
  version is refused by the stale-version check, and a decision on a superseded request is refused.
  `tests/test_fpna_concurrency.py` exercises simultaneous decisions on one subject.

## Migration rename 0122 -> 0122a
Two heads both called 0122 appeared when the deliverable-documents migration was merged. `rc3_extensions` is now
`0122a` (file `20261221_1805_0122a_rc3_extensions.py`, down_revision `0122`), and `0123` follows it. The chain is
linear: 0121, 0122, 0122a, 0123, 0124, 0125, 0125a, 0126 (0125 repairs the old 0122 clash; RC4 is 0125a). The revision id is the only change; the body is unchanged.
**Risk:** a database that already ran the old `0122` rc3 migration under that id is not recognised; this branch is unmerged,
so only local databases are affected (stamp them to `0122a`). Upgrade, downgrade and `alembic check` were run on a scratch database.

## Skipped contract checks in `tests/test_planning_contract.py`
Four paths changed because other teams merged work, not because of RC2 to RC4 changes: `/design-deliverables`,
`/design-deliverables/{row_id}`, `/structure`, `/towers/layout` (plus three new `/design-deliverables/{row_id}/document`
operations listed as added). They are skipped by name in `UPSTREAM_CHANGED`; every other frozen operation is still compared exactly.

## Unrelated changes in the tree
Edits to `app/modules/forecast/*`, `finance/*`, `planhub/*` and docs under `docs/sales-planning` come from earlier RC3 and RC3.1
work and from the RC4 integration points; they are listed in `docs/fpna/IMPLEMENTATION_STATUS.md`.
