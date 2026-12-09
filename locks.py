"""Taking turns per journal.

Applies to one journal run one at a time, so two can't both create the same
issue or section, or add the same new articles. They used to lock the
journal's own row, but on Postgres and MySQL that also holds up every insert
of a row pointing at the journal (a submission, a role) for as long as the
apply runs. These locks block only other batch applies.
"""

from django.db import IntegrityError, connection, transaction

# The first half of Postgres's two-number advisory lock key, so these locks
# don't collide with other users of advisory locks. "BTCH" in ASCII.
ADVISORY_NAMESPACE = 0x42544348


def lock_journal(journal_id):
    """Wait for, and hold until the end of the current transaction, the
    batch lock for this journal. Call inside transaction.atomic(). Taking
    it again in the same transaction is fine."""
    if not connection.in_atomic_block:
        raise RuntimeError("lock_journal() must be called inside a transaction")
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s, %s)", [ADVISORY_NAMESPACE, int(journal_id)])
        return
    # Elsewhere, a row of the plugin's own, locked like any row: released
    # with the transaction, rolled back or not, and holding up nothing else.
    from plugins.batch.models import JournalLock

    if not JournalLock.objects.filter(journal_id=journal_id).exists():
        try:
            with transaction.atomic():
                JournalLock.objects.create(journal_id=journal_id)
        except IntegrityError:
            pass  # Another apply made it first.
    JournalLock.objects.select_for_update().filter(journal_id=journal_id).first()
