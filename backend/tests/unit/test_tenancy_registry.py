"""Startup tenant classification must be explicit, complete and fail closed."""

import importlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.db import Base
from app.tenancy import registry

_BACKEND = Path(__file__).resolve().parents[2]
_ENTITY_MODULES = tuple(
    f'app.{path.parent.name}.entities'
    for path in sorted((_BACKEND / 'app').glob('*/entities.py'))
)


def _has_org_column(mapper) -> bool:
    return any(column.name == 'organization_id' for column in mapper.columns)


def _import_all_entities() -> None:
    for module in _ENTITY_MODULES:
        importlib.import_module(module)


def test_tenant_global_and_parent_sets_partition_every_mapped_class():
    _import_all_entities()
    registry.startup_registration()

    mappers = list(Base.registry.mappers)
    tenant = {mapper.class_ for mapper in mappers if _has_org_column(mapper)}
    global_tables = {
        mapper.class_ for mapper in mappers
        if not _has_org_column(mapper)
        and mapper.class_.__name__ in registry._GLOBAL_TABLE_NAMES
    }
    parent_scoped = {
        mapper.class_ for mapper in mappers
        if not _has_org_column(mapper)
        and mapper.class_.__name__ in registry._PARENT_SCOPED_TABLE_NAMES
    }

    assert tenant | global_tables | parent_scoped == {mapper.class_ for mapper in mappers}
    assert tenant.isdisjoint(global_tables)
    assert tenant.isdisjoint(parent_scoped)
    assert global_tables.isdisjoint(parent_scoped)
    # The live registry reflects the same classification as the current mappers.
    assert registry.TENANT_MODELS == tenant
    assert registry.GLOBAL_TABLES == global_tables


def _fake_base(**mapper_fields) -> SimpleNamespace:
    mapper = SimpleNamespace(
        columns=[SimpleNamespace(name='id')],
        local_table=SimpleNamespace(name='rogue_model'),
        **mapper_fields,
    )
    return SimpleNamespace(registry=SimpleNamespace(mappers=[mapper]))


def test_unclassified_mapped_class_raises_at_startup(monkeypatch):
    rogue = type('RogueModel', (), {})
    monkeypatch.setattr(registry, 'Base', _fake_base(class_=rogue))
    monkeypatch.setattr(registry, 'TENANT_MODELS', set())
    monkeypatch.setattr(registry, 'GLOBAL_TABLES', set())

    with pytest.raises(RuntimeError, match=r'RogueModel.*rogue_model.*organization_id'):
        registry.startup_registration()


def test_model_with_organization_id_is_tenant_even_with_global_name(monkeypatch):
    tenant_cls = type('Plan', (), {})
    mapper = SimpleNamespace(
        class_=tenant_cls,
        columns=[SimpleNamespace(name='organization_id')],
        local_table=SimpleNamespace(name='plan'),
    )
    tenant: set = set()
    global_tables: set = set()
    monkeypatch.setattr(registry, 'Base', SimpleNamespace(
        registry=SimpleNamespace(mappers=[mapper]),
    ))
    monkeypatch.setattr(registry, 'TENANT_MODELS', tenant)
    monkeypatch.setattr(registry, 'GLOBAL_TABLES', global_tables)

    registry.startup_registration()

    assert tenant_cls in tenant
    assert global_tables == set()


def test_explicitly_parent_scoped_class_is_accepted(monkeypatch):
    parent_cls = type('ParentRow', (), {})
    mapper = SimpleNamespace(
        class_=parent_cls,
        columns=[SimpleNamespace(name='id')],
        local_table=SimpleNamespace(name='parent_row'),
    )
    monkeypatch.setattr(registry, 'Base', SimpleNamespace(
        registry=SimpleNamespace(mappers=[mapper]),
    ))
    monkeypatch.setattr(registry, 'TENANT_MODELS', set())
    monkeypatch.setattr(registry, 'GLOBAL_TABLES', set())
    monkeypatch.setattr(registry, '_PARENT_SCOPED_TABLE_NAMES', frozenset({'ParentRow'}))

    registry.startup_registration()  # must not raise
