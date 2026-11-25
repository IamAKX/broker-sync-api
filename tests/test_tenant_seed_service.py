"""Control-flow tests for app.services.tenant_seed_service — no real
Postgres in this test environment (see test_strategies_formula_settings.py's
own note), so these verify the gating/branching logic (empty vs non-empty,
no admin tenant found, admin schema == target schema) against a minimal
fake session rather than exercising real SQL. Same asyncio.run(...) pattern
test_inception.py already uses for its own async service functions.

The actual cross-schema SQL (INSERT ... SELECT preserving ids, sequence
resets, JSONB casts, user_id remap) was validated separately against the
real deployed Postgres instance using disposable throwaway schemas
(scripts/_dry_run_seed_test.py, run once by hand and discarded — not part
of this suite since it needs a live DB) before this shipped.
"""

import asyncio
import uuid

from app.services import tenant_seed_service as svc


class _FakeResult:
    def __init__(self, rows=None, rowcount=0):
        self._rows = rows or []
        self.rowcount = rowcount

    def first(self):
        return self._rows[0] if self._rows else None

    def mappings(self):
        return self

    def all(self):
        return self._rows


class _FakeScalars:
    def __init__(self, values):
        self._values = values

    def scalars(self):
        return self

    def all(self):
        return self._values


class _FakeSession:
    """Enough of AsyncSession's surface for seed_tenant_from_admin: routes
    each execute()/scalar() call to a small set of canned responses keyed
    by a substring of the SQL text, so the test controls exactly what each
    branch sees without a real connection."""

    def __init__(self, admin_row=None, counts=None, select_rows=None, columns=None, dates=None,
                 insert_rowcount=1):
        self.admin_row = admin_row          # (schema_name, user_id) or None
        self.columns = columns or {}        # table -> [column names] (information_schema)
        self.dates = dates or []            # DISTINCT trade_date result
        self.insert_rowcount = insert_rowcount
        self.params: list = []
        self.counts = counts or {}          # substring -> int, checked in order
        self.select_rows = select_rows or {}  # substring -> list[dict]
        self.executed: list[str] = []

    async def execute(self, stmt, params=None):
        sql = str(stmt)
        self.executed.append(sql)
        self.params.append(params)
        if "information_schema.columns" in sql:
            return _FakeResult([(c,) for c in self.columns.get(params["table"], [])])
        if "SELECT DISTINCT trade_date" in sql:
            return _FakeScalars(self.dates)
        if 'FROM "Tenant"' in sql:
            return _FakeResult([self.admin_row] if self.admin_row else [])
        for key, rows in self.select_rows.items():
            if key in sql and sql.strip().upper().startswith("SELECT"):
                return _FakeResult(rows)
        if sql.strip().upper().startswith("INSERT"):
            return _FakeResult(rowcount=self.insert_rowcount)
        return _FakeResult()

    async def scalar(self, stmt, params=None):
        sql = str(stmt)
        self.executed.append(sql)
        for key, value in self.counts.items():
            if key in sql:
                return value
        return 0


def test_no_admin_tenant_returns_empty_report():
    session = _FakeSession(admin_row=None)
    report = asyncio.run(svc.seed_tenant_from_admin(session, "some_dss", uuid.uuid4()))
    assert report == {}


def test_target_is_admin_schema_is_a_noop():
    admin_id = uuid.uuid4()
    session = _FakeSession(admin_row=("hari_dss", admin_id))
    report = asyncio.run(svc.seed_tenant_from_admin(session, "hari_dss", admin_id))
    assert report == {}


def test_group_a_skipped_when_target_stock_not_empty():
    session = _FakeSession(counts={'"Stock"': 5})
    report = asyncio.run(svc._seed_group_a(session, "hari_dss", "krishna_dss"))
    assert all(v == "skipped (target already has data)" for v in report.values())
    assert set(report.keys()) == set(svc.GROUP_A_TABLES)


def test_group_a_copies_and_resets_sequences_when_target_stock_empty():
    session = _FakeSession(counts={'"Stock"': 0})
    report = asyncio.run(svc._seed_group_a(session, "hari_dss", "krishna_dss"))
    assert all("copied" in v for v in report.values())
    # A setval() call for each serial table (Stock, Metric).
    setval_calls = [s for s in session.executed if "setval" in s]
    assert len(setval_calls) == len(svc._GROUP_A_SERIAL_TABLES)


def test_group_b_table_skipped_when_target_user_already_has_rows():
    session = _FakeSession(counts={'"SavedStrategy" WHERE user_id': 1})
    outcome = asyncio.run(svc._copy_strategy_shaped(
        session, "SavedStrategy", "hari_dss", uuid.uuid4(), "krishna_dss", uuid.uuid4(),
    ))
    assert outcome == "skipped (target already has data)"


def test_group_b_table_copies_with_fresh_id_and_remapped_user():
    admin_user = uuid.uuid4()
    target_user = uuid.uuid4()
    admin_row = {
        "name": "VAH Buy", "active": True, "category": "Daily",
        "columns": [{"name": "VAH Buy"}], "row_filter": [],
    }
    session = _FakeSession(
        counts={'"SavedStrategy" WHERE user_id': 0},
        select_rows={'"SavedStrategy" WHERE user_id': [admin_row]},
    )
    outcome = asyncio.run(svc._copy_strategy_shaped(
        session, "SavedStrategy", "hari_dss", admin_user, "akash_dss", target_user,
    ))
    assert outcome == "copied (1 rows)"
    insert_calls = [s for s in session.executed if s.strip().upper().startswith("INSERT")]
    assert len(insert_calls) == 1


def test_variable_shaped_table_nothing_to_copy_when_admin_has_none():
    session = _FakeSession(counts={'"FormulaVariable" WHERE user_id': 0}, select_rows={})
    outcome = asyncio.run(svc._copy_variable_shaped(
        session, "FormulaVariable", "hari_dss", uuid.uuid4(), "akash_dss", uuid.uuid4(),
    ))
    assert outcome == "nothing to copy"


def test_full_seed_combines_group_a_and_group_b_reports():
    admin_id = uuid.uuid4()
    session = _FakeSession(
        admin_row=("hari_dss", admin_id),
        counts={'"Stock"': 0},  # Group A copies; every Group B table also reads as empty (0)
    )
    report = asyncio.run(svc.seed_tenant_from_admin(session, "krishna_dss", uuid.uuid4()))
    assert set(svc.GROUP_A_TABLES).issubset(report.keys())
    assert set(svc.GROUP_B_TABLES).issubset(report.keys())


_SNAPSHOT_COLS = ["trade_date", "stock_id", "metric_id", "value_number", "value_text", "updated_at"]


def test_group_a_copies_dated_tables_one_trade_date_per_statement():
    """The 2026-11-24 signup failed because one INSERT ... SELECT of the
    whole LmvDailySnapshot (~1.5M rows) hit the 30s statement_timeout.
    Each statement must cover one trade_date, so it stays the same size
    however many days the admin accumulates."""
    days = ["2026-11-20", "2026-11-23", "2026-11-24"]
    session = _FakeSession(
        counts={'"Stock"': 0}, columns={"LmvDailySnapshot": _SNAPSHOT_COLS}, dates=days,
        insert_rowcount=17000,
    )
    copied = asyncio.run(svc._copy_group_a_table(session, "hari_dss", "sdr_dss", "LmvDailySnapshot"))
    inserts = [(sql, p) for sql, p in zip(session.executed, session.params) if sql.startswith("INSERT")]
    assert len(inserts) == len(days)
    assert [p["day"] for _, p in inserts] == days
    assert all("WHERE trade_date = :day" in sql for sql, _ in inserts)
    assert copied == 17000 * len(days)


def test_group_a_names_columns_instead_of_select_star():
    session = _FakeSession(columns={"Stock": ["id", "symbol", "display_name", "is_active"]})
    asyncio.run(svc._copy_group_a_table(session, "hari_dss", "sdr_dss", "Stock"))
    insert = next(s for s in session.executed if s.startswith("INSERT"))
    assert "SELECT *" not in insert
    assert '("id", "symbol", "display_name", "is_active")' in insert
    assert "WHERE trade_date" not in insert  # undated table: one statement


def test_group_a_locks_target_stock_before_the_empty_check():
    session = _FakeSession(counts={'"Stock"': 0})
    asyncio.run(svc._seed_group_a(session, "hari_dss", "sdr_dss"))
    lock = next(i for i, s in enumerate(session.executed) if s.startswith("LOCK TABLE"))
    count = next(i for i, s in enumerate(session.executed) if "COUNT(*)" in s)
    assert '"sdr_dss"."Stock"' in session.executed[lock]
    assert lock < count


def test_seed_raises_statement_timeout_for_its_own_transaction_only():
    session = _FakeSession(admin_row=("hari_dss", uuid.uuid4()), counts={'"Stock"': 0})
    asyncio.run(svc.seed_tenant_from_admin(session, "sdr_dss", uuid.uuid4()))
    first_write = next(i for i, s in enumerate(session.executed) if s.startswith(("LOCK", "INSERT")))
    timeout = next(i for i, s in enumerate(session.executed) if "statement_timeout" in s)
    assert session.executed[timeout] == (
        f"SET LOCAL statement_timeout = {svc.settings.db_seed_statement_timeout_ms}")
    assert timeout < first_write


def test_user_setting_merges_per_key_keeping_the_users_own():
    """The new user's app saves 2 settings right after first login; the old
    whole-table skip then dropped all 24 of the admin's settings."""
    rows = [{"key": f"k{i}", "value": i} for i in range(24)]
    session = _FakeSession(select_rows={'"UserSetting" WHERE user_id': rows})
    # 22 inserted, 2 conflicted with the user's own keys.
    results = iter([1] * 22 + [0] * 2)

    original = session.execute

    async def execute(stmt, params=None):
        if str(stmt).startswith("INSERT"):
            session.executed.append(str(stmt))
            return _FakeResult(rowcount=next(results))
        return await original(stmt, params)

    session.execute = execute
    outcome = asyncio.run(svc._copy_user_setting(
        session, "hari_dss", uuid.uuid4(), "sdr_dss", uuid.uuid4(),
    ))
    assert outcome == "copied (22 rows), kept the user's own 2"
    assert all("ON CONFLICT (user_id, key) DO NOTHING" in s for s in session.executed if s.startswith("INSERT"))


def test_reset_refuses_the_admin_schema():
    import pytest
    session = _FakeSession(admin_row=("hari_dss", uuid.uuid4()))
    with pytest.raises(ValueError):
        asyncio.run(svc.reset_seeded_data(session, "hari_dss", uuid.uuid4()))
    assert not any(s.startswith("DELETE") for s in session.executed)


def test_reset_clears_children_before_stock_and_only_the_users_strategies():
    user = uuid.uuid4()
    session = _FakeSession(admin_row=("hari_dss", uuid.uuid4()))
    asyncio.run(svc.reset_seeded_data(session, "sdr_dss", user))
    deletes = [s for s in session.executed if s.startswith("DELETE")]
    order = [next(t for t in svc.GROUP_A_TABLES if f'"sdr_dss"."{t}"' in d) for d in deletes[:6]]
    assert order[-2:] == ["Metric", "Stock"]
    assert all("hari_dss" not in d for d in deletes)
    assert not any('"UserSetting"' in d for d in deletes)
    assert all("WHERE user_id = :uid" in d for d in deletes[6:])
