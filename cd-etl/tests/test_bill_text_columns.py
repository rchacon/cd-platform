import json

import psycopg2
import pytest

from cd.etl import bills_common
from conftest import random_number

# Migration 0008's bills.text_versions / bills.text_sha256. 119th Congress is
# seeded by migration 0001. pg_conn lives in conftest.py.
CONGRESS = 119
VALID_SHA = "a" * 64


@pytest.fixture
def bill_number(pg_conn):
    number = random_number(29000, 32000)
    with pg_conn.cursor() as cursor:
        cursor.execute(
            bills_common.BILLS_UPSERT_SQL,
            (CONGRESS, "HR", number, "Test Bill Title", "Health", None, "hash-bill", None),
        )
    pg_conn.commit()
    yield number
    pg_conn.rollback()
    with pg_conn.cursor() as cursor:
        cursor.execute(
            "DELETE FROM bills WHERE congress = %s AND bill_type = 'HR' AND bill_number = %s",
            (CONGRESS, number),
        )
    pg_conn.commit()


def _set(pg_conn, bill_number, column, value):
    with pg_conn.cursor() as cursor:
        cursor.execute(
            f"UPDATE bills SET {column} = %s WHERE congress = %s AND bill_type = 'HR' AND bill_number = %s",
            (value, CONGRESS, bill_number),
        )
    pg_conn.commit()


def _get(pg_conn, bill_number):
    with pg_conn.cursor() as cursor:
        cursor.execute(
            "SELECT text_versions, text_sha256 FROM bills "
            "WHERE congress = %s AND bill_type = 'HR' AND bill_number = %s",
            (CONGRESS, bill_number),
        )
        return cursor.fetchone()


def test_new_columns_default_to_null(pg_conn, bill_number):
    assert _get(pg_conn, bill_number) == (None, None)


def test_bills_upsert_leaves_text_columns_alone(pg_conn, bill_number):
    # sync_bill's existing upsert doesn't know about these columns yet, so a
    # refresh must not clobber whatever a later text sync wrote.
    versions = [{"type": "Introduced in House", "date": "2026-01-03", "s3_key": "bills/x.xml"}]
    _set(pg_conn, bill_number, "text_versions", json.dumps(versions))
    _set(pg_conn, bill_number, "text_sha256", VALID_SHA)

    with pg_conn.cursor() as cursor:
        cursor.execute(
            bills_common.BILLS_UPSERT_SQL,
            (CONGRESS, "HR", bill_number, "New Title", "Taxation", None, "hash-bill-2", None),
        )
    pg_conn.commit()

    assert _get(pg_conn, bill_number) == (versions, VALID_SHA)


@pytest.mark.parametrize("versions", [[], [{"type": "Enrolled Bill", "date": None}]])
def test_text_versions_accepts_arrays(pg_conn, bill_number, versions):
    _set(pg_conn, bill_number, "text_versions", json.dumps(versions))
    assert _get(pg_conn, bill_number)[0] == versions


@pytest.mark.parametrize("value", ['{"type": "Enrolled Bill"}', '"Enrolled Bill"', "null"])
def test_text_versions_rejects_non_arrays(pg_conn, bill_number, value):
    with pytest.raises(psycopg2.errors.CheckViolation):
        _set(pg_conn, bill_number, "text_versions", value)


def test_text_sha256_accepts_lowercase_hex(pg_conn, bill_number):
    sha = "0123456789abcdef" * 4
    _set(pg_conn, bill_number, "text_sha256", sha)
    assert _get(pg_conn, bill_number)[1] == sha


@pytest.mark.parametrize("value", ["A" * 64, "a" * 63, "a" * 65, "g" * 64, "", "a" * 64 + "\n"])
def test_text_sha256_rejects_malformed_hashes(pg_conn, bill_number, value):
    with pytest.raises(psycopg2.errors.CheckViolation):
        _set(pg_conn, bill_number, "text_sha256", value)
