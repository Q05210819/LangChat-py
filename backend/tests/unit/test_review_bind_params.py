"""Scope-rule bind renaming must rewrite each ``:name`` placeholder exactly once.

A per-name ``str.replace`` corrupts names that are prefixes of one another (``p1`` is a
prefix of ``p10``) and can cascade across a rename map. The renamer matches whole
identifiers in a single pass so every placeholder survives unchanged unless the map
contains that exact name.
"""

import json
import re
from types import SimpleNamespace

from cryptography.fernet import Fernet
from pydantic import SecretStr

from app.analysis.reviews import QueryReviewService, _rename_bind_params
from app.analysis.semantic import FieldRef
from app.settings import Settings

_BIND = re.compile(r':([A-Za-z_]\w*)')


def test_rename_bind_params_does_not_corrupt_prefix_names():
    renamed = {'p1': 'q1', 'p10': 'q10'}

    result = _rename_bind_params(':p1 = 1 AND :p10 = 2', renamed)

    assert result == ':q1 = 1 AND :q10 = 2'


def test_rename_bind_params_does_not_corrupt_overlapping_identifiers():
    renamed = {'foo': 'bar', 'foobar': 'baz'}

    result = _rename_bind_params(':foo = 1 AND :foobar = 2', renamed)

    assert result == ':bar = 1 AND :baz = 2'


def test_rename_bind_params_is_single_pass_without_cascading():
    renamed = {'p0': 'p1', 'p1': 'p2'}

    result = _rename_bind_params(':p0 AND :p1', renamed)

    assert result == ':p1 AND :p2'


def test_rename_bind_params_leaves_unknown_names_untouched():
    result = _rename_bind_params(':p1 AND :other', {'p1': 'p2'})

    assert result == ':p2 AND :other'


def _service() -> QueryReviewService:
    return QueryReviewService(Settings(
        _env_file=None,
        encryption_master_key=SecretStr(Fernet.generate_key().decode()),
    ))


def _literal(value):
    return {'literal': {'type': 'STRING', 'value': value}}


def test_apply_scope_rules_keeps_every_bind_name_bound():
    service = _service()
    review = SimpleNamespace(
        organization_id='org-scope',
        requester_id='user-scope',
        sql_template_with_bind_names='SELECT * FROM people',
    )
    fields = {
        'name': FieldRef(
            semantic_field_id='name', table='people', column='name', type='STRING',
        ),
    }
    datasource = SimpleNamespace(db_type='POSTGRESQL')
    in_values = [f'v{index}' for index in range(11)]
    rules = [
        SimpleNamespace(row_filter_json=json.dumps({
            'field': 'name', 'op': 'eq', 'value': _literal('alice'),
        })),
        SimpleNamespace(row_filter_json=json.dumps({
            'field': 'name', 'op': 'in', 'value': _literal(in_values),
        })),
    ]

    sql, params = service._apply_scope_rules(review, fields, rules, datasource)

    # Second rule renames p0..p10 to p1..p11; the old per-name replace would corrupt
    # p10 when renaming p1 and leave placeholders pointing at missing params.
    assert set(_BIND.findall(sql)) == set(params)
    assert params == {
        'p0': 'alice',
        **{f'p{index + 1}': value for index, value in enumerate(in_values)},
    }
    assert '"name" = :p0' in sql
    assert '"name" IN (:p1, :p2, :p3, :p4, :p5, :p6, :p7, :p8, :p9, :p10, :p11)' in sql
