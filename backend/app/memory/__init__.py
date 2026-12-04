"""Long-term memory: opt-in extraction, scoped storage, retrieval and cleanup.

The package boundary keeps three concerns separate: ``entities`` is the schema, ``access``
holds the owner/org predicate that every query must apply in SQL, and the services/jobs
implement confirm, edit, delete-tombstone and the asynchronous extract/embed/cleanup work.
"""