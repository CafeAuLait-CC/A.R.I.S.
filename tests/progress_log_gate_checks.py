"""Exercise real source-gate contention using each owner's existing genuine fixture."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

from aris.core.contracts import DomainError
from aris.modules.lyra.ledger_repo import UsageLedgerRepository


def source_gate_yields_without_spending_failures(owner, key, clock, monkeypatch):
    original_pending = owner.pending[key]
    _, scope, _ = original_pending
    cursors = dict(getattr(owner, "inventory_cursor", {}))
    more = set(getattr(owner, "inventory_more", ()))

    def actual_failure(*args, **kwargs):
        raise DomainError("DEPENDENCY_UNAVAILABLE", "Controlled original worker failure", 503)

    with monkeypatch.context() as patch:
        patch.setattr(owner.core, "removable_groups", actual_failure)
        assert owner.run_once() == {"state": "waiting", "reason": "DEPENDENCY_UNAVAILABLE"}
    assert owner.failures[key] == 1
    clock["now"] += timedelta(seconds=30)
    with owner.sessions.begin() as holding, ThreadPoolExecutor(max_workers=1) as pool:
        UsageLedgerRepository(holding).lock("node", scope.aggregate_id)
        for _ in range(4):
            value = pool.submit(owner.run_once).result(timeout=5)
            assert value == {"state": "waiting", "reason": "PROGRESS_GATE_BUSY"}
            assert owner.failures[key] == 1
            assert owner.next_due_at() == clock["now"] + timedelta(seconds=5)
            assert owner.run_once() == {"state": "idle"}
            with owner.sessions() as db:
                assert owner.core.failure_count(db, scope) == 1
                assert not owner.core.completed(db, scope)
            clock["now"] += timedelta(seconds=5)
    # Restore only RAM inventory so the fixture's original positive disposal,
    # publication race and write-budget checks can proceed on unchanged facts.
    owner.pending[key] = original_pending
    if hasattr(owner, "inventory_cursor"):
        owner.inventory_cursor = cursors
        owner.inventory_more = more
