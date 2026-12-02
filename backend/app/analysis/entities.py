"""Business datasource configuration.

Passwords never live in this table: ``credential_id`` points at the encrypted
``credentials`` row (purpose ``datasource:<id>``). ``structure_json`` is the operator's
semantic layer (business names, imported/enabled flags) and is the only thing the model
ever sees.
"""

from sqlalchemy import Boolean, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.auth.entities import Audit, Identity
from app.db import Base


class Datasource(Identity, Audit, Base):
    __tablename__ = 'aigc_datasource'

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id'), index=True,
    )
    # Added in 0012: datasources did not previously carry an owner. Backfilled from
    # ``creator``; rows that cannot be mapped stay NULL and are not org-wide readable.
    owner_id: Mapped[str | None] = mapped_column(ForeignKey('users.id'), index=True)
    department_id: Mapped[str | None] = mapped_column(String(50), index=True)
    name: Mapped[str] = mapped_column(String(200))
    db_type: Mapped[str] = mapped_column(String(20))
    host: Mapped[str] = mapped_column(String(255), default='')
    port: Mapped[int | None] = mapped_column(Integer)
    database_name: Mapped[str] = mapped_column(String(200), default='')
    url: Mapped[str] = mapped_column(String(1000), default='')
    username: Mapped[str] = mapped_column(String(200), default='')
    credential_id: Mapped[str | None] = mapped_column(
        ForeignKey('credentials.id', ondelete='SET NULL'),
    )
    schema_name: Mapped[str] = mapped_column(String(200), default='')
    structure_json: Mapped[str] = mapped_column(Text, default='')
    remark: Mapped[str] = mapped_column(String(1000), default='')
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
