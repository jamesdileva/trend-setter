"""The paper account: isolated simulated funds, fully persisted (task 1).

Current cash lives in ``app_settings`` (fast access); every cash-changing
event appends a ``balance_snapshots`` row with ``account_kind="paper"`` —
paper balances are structurally distinct from exchange snapshots and are
never rendered as exchange balances. Reset requires an explicit
confirmation flag (roadmap Sprint 9 task 8).
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import delete, select

from trendbot.database.models import BalanceSnapshot
from trendbot.database.repositories import SettingsRepository
from trendbot.database.session import Database

CASH_KEY = "paper_cash"
SESSION_START_KEY = "paper_session_started_at"
STARTING_BALANCE_KEY = "paper_starting_balance"
PAPER_ACCOUNT_KIND = "paper"
DEFAULT_STARTING_QUOTE = Decimal("1000")


class ResetNotConfirmedError(RuntimeError):
    """Paper-state reset was called without ``confirm=True``."""


class PaperAccount:
    """A simulated trading account (Sprint 27: scoped by account kind).

    Kind ``"paper"`` is the legacy EMA account and keeps the original
    ``paper_*`` settings keys/snapshot kind byte-for-byte; other kinds
    (``"donchian"``) use ``<kind>_cash`` etc. and snapshot rows under
    their own kind, so accounts never share cash.
    """

    def __init__(self, database: Database, account_kind: str = PAPER_ACCOUNT_KIND) -> None:
        self._db = database
        self._settings = SettingsRepository(database)
        self._kind = account_kind
        prefix = "paper" if account_kind == PAPER_ACCOUNT_KIND else account_kind
        self._cash_key = f"{prefix}_cash"
        self._session_key = f"{prefix}_session_started_at"
        self._starting_key = f"{prefix}_starting_balance"

    @property
    def account_kind(self) -> str:
        return self._kind

    def ensure_session(
        self, starting_quote: Decimal = DEFAULT_STARTING_QUOTE, *, now: datetime | None = None
    ) -> bool:
        """Start a paper session if none exists. Returns True when created."""
        moment = now or datetime.now(UTC)
        if self._settings.get(self._session_key) is not None:
            return False
        if self._settings.get(self._cash_key) is None:
            self._settings.set(self._cash_key, str(starting_quote))
            self._settings.set(self._starting_key, str(starting_quote))
            self._snapshot(moment, starting_quote, note="session_start")
        self._settings.set(self._session_key, moment.strftime("%Y-%m-%dT%H:%M:%SZ"))
        return True

    def cash(self) -> Decimal:
        raw = self._settings.get(self._cash_key)
        return Decimal(raw) if raw else DEFAULT_STARTING_QUOTE

    def starting_balance(self) -> Decimal:
        raw = self._settings.get(self._starting_key)
        return Decimal(raw) if raw else DEFAULT_STARTING_QUOTE

    def session_started_at(self) -> str | None:
        return self._settings.get(self._session_key)

    def apply_entry(self, notional: Decimal, fee: Decimal, *, now: datetime | None = None) -> None:
        cash = self.cash() - notional - fee
        self._settings.set(self._cash_key, str(cash))
        self._snapshot(now or datetime.now(UTC), cash, note="entry")

    def apply_exit(self, proceeds: Decimal, fee: Decimal, *, now: datetime | None = None) -> None:
        cash = self.cash() + proceeds - fee
        self._settings.set(self._cash_key, str(cash))
        self._snapshot(now or datetime.now(UTC), cash, note="exit")

    def record_equity(self, equity: Decimal, *, now: datetime | None = None) -> None:
        self._snapshot(now or datetime.now(UTC), equity, note="mark")

    def snapshots(self, limit: int = 50) -> list[BalanceSnapshot]:
        with self._db.session() as session:
            rows = session.scalars(
                select(BalanceSnapshot)
                .where(BalanceSnapshot.account_kind == self._kind)
                .order_by(BalanceSnapshot.captured_at.desc(), BalanceSnapshot.id.desc())
                .limit(limit)
            ).all()
            return list(rows)

    def reset(self, *, confirm: bool = False) -> None:
        """Wipe paper state and start a fresh session. Requires confirmation."""
        if not confirm:
            raise ResetNotConfirmedError(
                "Resetting the paper account wipes simulated balances, positions, "
                "and history. Call again with confirm=true to proceed."
            )
        with self._db.session() as session:
            session.execute(
                delete(BalanceSnapshot).where(BalanceSnapshot.account_kind == self._kind)
            )
        self._settings.set(self._cash_key, str(DEFAULT_STARTING_QUOTE))
        self._settings.set(self._starting_key, str(DEFAULT_STARTING_QUOTE))
        self._settings.set(self._session_key, datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"))
        self._snapshot(datetime.now(UTC), DEFAULT_STARTING_QUOTE, note="reset")

    def export_state(self) -> dict[str, object]:
        """JSON-safe paper state for export (no secrets by construction)."""
        snapshots = [self._snapshot_dict(row) for row in self.snapshots(limit=200)]
        return {
            "account_kind": self._kind,
            "cash": str(self.cash()),
            "starting_balance": str(self.starting_balance()),
            "session_started_at": self.session_started_at(),
            "snapshots": snapshots,
        }

    def _snapshot(self, moment: datetime, equity: Decimal, *, note: str) -> None:
        with self._db.session() as session:
            session.add(
                BalanceSnapshot(
                    account_kind=self._kind,
                    currency="USD",
                    available=equity,
                    hold=Decimal(0),
                    captured_at=moment,
                )
            )

    @staticmethod
    def _snapshot_dict(row: BalanceSnapshot) -> dict[str, object]:
        return {
            "account_kind": row.account_kind,
            "currency": row.currency,
            "available": str(row.available),
            "captured_at": row.captured_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
