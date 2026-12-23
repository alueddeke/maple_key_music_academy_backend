"""
MAP-453: the database gives `student_billing_enabled` its Off value.

An app version from before migration 0092 does not know the column, so its
INSERTs into the user table and the user history table leave it out. These
tests write the same way, with raw SQL. A write through the ORM always sends a
value, so it would pass with or without the database default.
"""
import pytest
from django.contrib.auth import get_user_model
from django.db import connection

User = get_user_model()
HistoricalUser = User.history.model

SWITCH_COLUMN = User._meta.get_field('student_billing_enabled').column

pytestmark = pytest.mark.django_db


def _copy_row_without_switch(model, source_pk, replace=None):
    """
    Insert a copy of one row with every column of the table except the primary
    key and the switch. `replace` gives a new value for a column that cannot
    repeat. Returns the primary key of the new row.
    """
    replace = replace or {}
    quote = connection.ops.quote_name
    table = model._meta.db_table
    pk_column = model._meta.pk.column
    with connection.cursor() as cursor:
        columns = [
            column.name
            for column in connection.introspection.get_table_description(cursor, table)
            if column.name not in (pk_column, SWITCH_COLUMN)
        ]
        cursor.execute(
            f'INSERT INTO {quote(table)} ({", ".join(quote(c) for c in columns)}) '
            f'SELECT {", ".join("%s" if c in replace else quote(c) for c in columns)} '
            f'FROM {quote(table)} WHERE {quote(pk_column)} = %s '
            f'RETURNING {quote(pk_column)}',
            [*(replace[c] for c in columns if c in replace), source_pk],
        )
        return cursor.fetchone()[0]


def test_user_insert_without_switch_value_defaults_to_off(student_user):
    # The copied row is On, so Off on the new row can only come from the database.
    assert student_user.student_billing_enabled is True

    new_pk = _copy_row_without_switch(
        User, student_user.pk, replace={'email': 'older-image@test.com'},
    )

    assert User.objects.get(pk=new_pk).student_billing_enabled is False


def test_historical_user_insert_without_switch_value_defaults_to_off(student_user):
    source = student_user.history.latest()
    assert source.student_billing_enabled is True

    new_pk = _copy_row_without_switch(HistoricalUser, source.pk)

    assert HistoricalUser.objects.get(pk=new_pk).student_billing_enabled is False
