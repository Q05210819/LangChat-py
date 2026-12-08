"""Whole-deployment backup / restore-drill tooling (M2).

This package is deliberately separate from :mod:`app.tenancy.backup`: that CLI restores
*one tenant* logically through the ORM, while this package produces a deployment-level
artifact (``pg_dump -Fc`` + file-volume tar + optional S3 objects) that is encrypted at
rest and restored into a scratch database for a drill. Keeping them apart means the
operator tool never has to be loaded by the API, and the tenant CLI never grows a
dependency on host binaries such as ``pg_dump``.

The submodules are imported lazily by the CLI so ``app.tenancy.export`` can read the
Alembic head from :mod:`app.backup.alembic` without dragging in every tool module.
"""