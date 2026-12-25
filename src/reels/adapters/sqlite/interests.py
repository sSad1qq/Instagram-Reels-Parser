"""Журналы явных и автоматических попыток отметить интерес в Instagram."""

import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass
from itertools import islice

from reels.adapters.instagram.fields import reel_code, reel_url
from reels.adapters.sqlite.control import collection_enabled
from reels.adapters.sqlite.database import require_active, transaction
from reels.domain.preferences import INNUENDO_RULE_VERSION

# Дополнение к схеме 15. До первой попытки чтение работает и без этой таблицы.
# Если процесс оборвался после резерва, кнопка уже могла сработать.
_REGISTRY = """
    CREATE TABLE IF NOT EXISTS interest_attempts (
        event_id INTEGER PRIMARY KEY REFERENCES feedback_events(id),
        show_id INTEGER NOT NULL REFERENCES shows(id),
        status TEXT NOT NULL DEFAULT 'claimed' CHECK (status IN ('claimed', 'applied', 'unknown')),
        claimed_at INTEGER NOT NULL DEFAULT (unixepoch()),
        finished_at INTEGER
    )
"""

# Ролик можно отклонить ещё до захвата. Такое нажатие не создаёт карточку,
# событие Telegram или пример в профиле предпочтений владельца.
_AUTO_REGISTRY = """
    CREATE TABLE IF NOT EXISTS auto_interest_attempts (
        recipient_id INTEGER NOT NULL CHECK (recipient_id > 0),
        reel_code TEXT NOT NULL COLLATE BINARY,
        rule_id INTEGER NOT NULL REFERENCES preference_versions(id),
        reason TEXT NOT NULL CHECK (reason IN ('ai', 'language', 'codex')),
        status TEXT NOT NULL DEFAULT 'claimed' CHECK (status IN ('claimed', 'applied', 'unknown')),
        claimed_at INTEGER NOT NULL DEFAULT (unixepoch()),
        finished_at INTEGER,
        PRIMARY KEY (recipient_id, reel_code)
    )
"""

_VOTES = """
    SELECT f.reel_code, f.rating, f.event_id, c.show_id, s.source_url
    FROM current_feedback f
    JOIN captures c ON c.reel_code=f.reel_code
    JOIN shows s ON s.id=c.show_id AND s.reel_code=c.reel_code AND s.playing=1
    WHERE f.recipient_id=:owner
      AND ((f.rating='yes' AND f.content_signal=1) OR (f.rating='no' AND f.content_signal=-1))
      AND NOT EXISTS (SELECT 1 FROM preference_exclusions z WHERE z.item_id=f.id)
"""

# Уточнение причины создаёт новый event_id. Сравниваем направление с последней
# попыткой по этому же ролику и владельцу, включая попытки без подтверждения.
_LAST_MANUAL = """(
    SELECT e.rating FROM feedback_events e JOIN interest_attempts a ON a.event_id=e.id
    WHERE e.item_id=f.id ORDER BY e.id DESC LIMIT 1
)"""

_AUTO_REFUSAL = """(
    SELECT 'no' FROM auto_interest_attempts a
    WHERE a.recipient_id=f.recipient_id AND a.reel_code=f.reel_code
)"""


@dataclass(frozen=True, repr=False)
class Interest:
    code: str
    positive: bool
    event_id: int
    show_id: int


class Interests:
    def __init__(self, db: sqlite3.Connection, owner: int):
        self.db = db
        self.owner = owner

    def _exists(self, table: str) -> bool:
        return (
            self.db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone()
            is not None
        )

    def _enabled(self) -> bool:
        return (
            collection_enabled(self.db)
            and not self.db.execute(
                "SELECT 1 FROM collector_pause UNION ALL SELECT 1 FROM recovery_hold"
            ).fetchone()
        )

    def _votes(self, code: str | None, *, pending: bool) -> Iterator[Interest]:
        query = _VOTES
        if code is not None:
            query += " AND f.reel_code=:code"
        if pending:
            # Автоматический отказ возможен только до первой карточки владельца.
            # Его учитываем, пока явная оценка не привела к новому нажатию.
            manual = _LAST_MANUAL if self._exists("interest_attempts") else "NULL"
            auto = _AUTO_REFUSAL if self._exists("auto_interest_attempts") else "NULL"
            query += f" AND f.rating IS NOT coalesce({manual}, {auto})"
        for row in self.db.execute(
            query + " ORDER BY f.event_id DESC", {"owner": self.owner, "code": code}
        ):
            if reel_code(row["source_url"]) == row["reel_code"]:
                yield Interest(
                    row["reel_code"], row["rating"] == "yes", row["event_id"], row["show_id"]
                )

    def vote(self, code: str) -> Interest | None:
        """Для досмотра важна сама оценка, даже если кнопка уже была нажата."""
        return next(self._votes(code, pending=False), None) if code else None

    def choice(self, code: str) -> Interest | None:
        return next(self._votes(code, pending=True), None) if code else None

    def pending(self, limit: int) -> list[Interest]:
        return list(islice(self._votes(None, pending=True), limit))

    def claim(self, item: Interest) -> bool:
        """Вызывать только перед нажатием найденной кнопки на проверенном ролике."""
        # Резерв должен пережить сбой сразу после возврата True.
        if self.db.in_transaction:
            return False
        with transaction(self.db):
            if not self._enabled() or self.choice(item.code) != item:
                return False
            self.db.execute(_REGISTRY)
            self.db.execute(
                "INSERT INTO interest_attempts(event_id, show_id) VALUES (?, ?)",
                (item.event_id, item.show_id),
            )
            return True

    def _auto_rule(self, code: str, reason: str) -> int | None:
        if reason not in ("ai", "language", "codex") or not isinstance(code, str):
            return None
        try:
            reel_url(code)
        except ValueError:
            return None
        if not self._enabled():
            return None
        latest = self.db.execute(
            """SELECT id, rules, focus FROM preference_versions
               WHERE recipient_id=? ORDER BY id DESC LIMIT 1""",
            (self.owner,),
        ).fetchone()
        if (
            not latest
            or latest["rules"] != INNUENDO_RULE_VERSION
            or latest["focus"] != "interaction"
        ):
            return None
        key = (self.owner, code)
        if self.db.execute(
            """SELECT 1 FROM feedback_items WHERE recipient_id=? AND reel_code=?
               UNION ALL SELECT 1 FROM deliveries WHERE recipient_id=? AND reel_code=?""",
            (*key, *key),
        ).fetchone():
            return None
        if (
            self._exists("auto_interest_attempts")
            and self.db.execute(
                "SELECT 1 FROM auto_interest_attempts WHERE recipient_id=? AND reel_code=?", key
            ).fetchone()
        ):
            return None
        if reason == "codex":
            from reels.adapters.sqlite.misses import confirmed_miss

            if not confirmed_miss(self.db, self.owner, code):
                return None
        return int(latest["id"])

    def automatic(self, code: str, reason: str) -> bool:
        """Проверка видимого ролика до поиска кнопки, без записи в журнал."""
        return self._auto_rule(code, reason) is not None

    def claim_auto(self, code: str, reason: str) -> bool:
        """Повторно проверяем условия и фиксируем попытку до нажатия «Не интересно»."""
        if self.db.in_transaction:
            return False
        with transaction(self.db):
            rule = self._auto_rule(code, reason)
            if rule is None:
                return False
            self.db.execute(_AUTO_REGISTRY)
            self.db.execute(
                """INSERT INTO auto_interest_attempts(recipient_id, reel_code, rule_id, reason)
                   VALUES (?, ?, ?, ?)""",
                (self.owner, code, rule, reason),
            )
            return True

    def finish_auto(self, code: str, status: str) -> None:
        if status not in ("applied", "unknown"):
            raise ValueError("Недопустимый результат нажатия")
        with transaction(self.db):
            require_active(self.db)
            self.db.execute(_AUTO_REGISTRY)
            changed = self.db.execute(
                """UPDATE auto_interest_attempts SET status=?, finished_at=unixepoch()
                   WHERE recipient_id=? AND reel_code=? AND status='claimed'""",
                (status, self.owner, code),
            )
            if not changed.rowcount:
                raise ValueError("Нет незавершённой автоматической попытки для этого ролика")

    def finish(self, item: Interest, status: str) -> None:
        """Сохраняем результат нажатия, даже если оценка за это время изменилась."""
        if status not in ("applied", "unknown"):
            raise ValueError("Недопустимый результат нажатия")
        with transaction(self.db):
            require_active(self.db)
            self.db.execute(_REGISTRY)
            changed = self.db.execute(
                """UPDATE interest_attempts SET status=?, finished_at=unixepoch()
                   WHERE event_id=? AND show_id=? AND status='claimed'
                     AND EXISTS (SELECT 1 FROM feedback_events e
                                 JOIN feedback_items i ON i.id=e.item_id
                                 WHERE e.id=interest_attempts.event_id AND i.recipient_id=?
                                   AND i.reel_code=? AND e.rating=?)""",
                (
                    status,
                    item.event_id,
                    item.show_id,
                    self.owner,
                    item.code,
                    "yes" if item.positive else "no",
                ),
            )
            if not changed.rowcount:
                raise ValueError("Нет незавершённой попытки для этой оценки")
