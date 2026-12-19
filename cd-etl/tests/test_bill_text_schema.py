import hashlib
import json

import psycopg2
import pytest

from cd.etl import bills_common
from conftest import random_number

# Migration 0008's bills.text_versions and bill_texts. 119th Congress is
# seeded by migration 0001. pg_conn lives in conftest.py. bill_number is a
# smallint; this range stays clear of the other modules' 20000-28999.
CONGRESS = 119
XML = b'<?xml version="1.0"?><bill><section>Sec. 1.</section></bill>'

INSERT_TEXT_SQL = """
    INSERT INTO bill_texts (bill_id, version_code, source_url, xml)
    VALUES (%s, %s, %s, %s)
    ON CONFLICT (bill_id) DO UPDATE SET
        version_code = EXCLUDED.version_code,
        source_url = EXCLUDED.source_url,
        xml = EXCLUDED.xml,
        fetched_at = NOW()
"""


@pytest.fixture
def bill(pg_conn):
    """Yields (bill_number, bill_id) for a throwaway bill."""
    number = random_number(29000, 32000)
    with pg_conn.cursor() as cursor:
        cursor.execute(
            bills_common.BILLS_UPSERT_SQL,
            (CONGRESS, "HR", number, "Test Bill Title", "Health", None, "hash-bill", None),
        )
        cursor.execute(
            "SELECT bill_id FROM bills WHERE congress = %s AND bill_type = 'HR' AND bill_number = %s",
            (CONGRESS, number),
        )
        bill_id = cursor.fetchone()[0]
    pg_conn.commit()
    yield number, bill_id
    pg_conn.rollback()
    with pg_conn.cursor() as cursor:
        cursor.execute("DELETE FROM bills WHERE bill_id = %s", (bill_id,))
    pg_conn.commit()


def _execute(pg_conn, sql, params):
    with pg_conn.cursor() as cursor:
        cursor.execute(sql, params)
    pg_conn.commit()


def _fetchone(pg_conn, sql, params):
    with pg_conn.cursor() as cursor:
        cursor.execute(sql, params)
        return cursor.fetchone()


def _store_text(pg_conn, bill_id, xml=XML, version_code="ih"):
    _execute(
        pg_conn,
        INSERT_TEXT_SQL,
        (bill_id, version_code, f"https://example.test/BILLS-{version_code}.xml", psycopg2.Binary(xml)),
    )


# --- bills.text_versions ---------------------------------------------------


def _set_versions(pg_conn, bill_id, value):
    _execute(pg_conn, "UPDATE bills SET text_versions = %s WHERE bill_id = %s", (value, bill_id))


def _versions(pg_conn, bill_id):
    return _fetchone(pg_conn, "SELECT text_versions FROM bills WHERE bill_id = %s", (bill_id,))[0]


def test_text_versions_defaults_to_null(pg_conn, bill):
    assert _versions(pg_conn, bill[1]) is None


@pytest.mark.parametrize("versions", [[], [{"type": "Enrolled Bill", "date": None}]])
def test_text_versions_accepts_arrays(pg_conn, bill, versions):
    _set_versions(pg_conn, bill[1], json.dumps(versions))
    assert _versions(pg_conn, bill[1]) == versions


@pytest.mark.parametrize("value", ['{"type": "Enrolled Bill"}', '"Enrolled Bill"', "null"])
def test_text_versions_rejects_non_arrays(pg_conn, bill, value):
    with pytest.raises(psycopg2.errors.CheckViolation):
        _set_versions(pg_conn, bill[1], value)


def test_bills_upsert_leaves_text_versions_alone(pg_conn, bill):
    # sync_bill's existing upsert doesn't know about this column yet, so a
    # refresh must not clobber what a later text sync wrote.
    number, bill_id = bill
    versions = [{"type": "Introduced in House", "date": "2026-01-03"}]
    _set_versions(pg_conn, bill_id, json.dumps(versions))

    _execute(
        pg_conn,
        bills_common.BILLS_UPSERT_SQL,
        (CONGRESS, "HR", number, "New Title", "Taxation", None, "hash-bill-2", None),
    )

    assert _versions(pg_conn, bill_id) == versions


# --- bill_texts --------------------------------------------------------------


def test_text_sha256_is_generated_from_the_stored_bytes(pg_conn, bill):
    _store_text(pg_conn, bill[1])

    row = _fetchone(pg_conn, "SELECT text_sha256, xml FROM bill_texts WHERE bill_id = %s", (bill[1],))

    assert row[0] == hashlib.sha256(XML).hexdigest()
    assert bytes(row[1]) == XML


def test_text_sha256_follows_an_overwrite(pg_conn, bill):
    newer = XML.replace(b"Sec. 1.", b"Sec. 1. Amended.")
    _store_text(pg_conn, bill[1], version_code="ih")
    _store_text(pg_conn, bill[1], xml=newer, version_code="eh")

    rows = _fetchone(
        pg_conn,
        "SELECT count(*), max(version_code), max(text_sha256) FROM bill_texts WHERE bill_id = %s",
        (bill[1],),
    )

    assert rows == (1, "eh", hashlib.sha256(newer).hexdigest())


def test_text_sha256_is_not_writable(pg_conn, bill):
    with pytest.raises(psycopg2.errors.GeneratedAlways):
        _execute(
            pg_conn,
            "INSERT INTO bill_texts (bill_id, version_code, source_url, xml, text_sha256) "
            "VALUES (%s, 'ih', 'https://example.test', %s, %s)",
            (bill[1], psycopg2.Binary(XML), "0" * 64),
        )


@pytest.mark.parametrize("code", ["ENR", "", "enr.xml", "e h"])
def test_version_code_rejects_non_codes(pg_conn, bill, code):
    with pytest.raises(psycopg2.errors.CheckViolation):
        _store_text(pg_conn, bill[1], version_code=code)


def test_bill_texts_requires_an_existing_bill(pg_conn):
    with pytest.raises(psycopg2.errors.ForeignKeyViolation):
        _store_text(pg_conn, -1)
    pg_conn.rollback()


def test_deleting_a_bill_deletes_its_text(pg_conn, bill):
    _store_text(pg_conn, bill[1])

    _execute(pg_conn, "DELETE FROM bills WHERE bill_id = %s", (bill[1],))

    assert _fetchone(pg_conn, "SELECT count(*) FROM bill_texts WHERE bill_id = %s", (bill[1],)) == (0,)
