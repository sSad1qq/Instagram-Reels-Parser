"""Доставка проверенных диалогов из ленты независимо от дневной подборки."""

from reels.adapters.sqlite.control import collection_enabled
from reels.adapters.sqlite.database import require_active, transaction
from reels.adapters.sqlite.digest import _inputs, _revision, _seen
from reels.adapters.sqlite.feed import available_feed_shows
from reels.adapters.sqlite.outbox import Outbox
from reels.adapters.sqlite.preferences import current_version
from reels.domain.digest import select
from reels.domain.preferences import ENGLISH_RULE_VERSION, INNUENDO_RULE_VERSION

# Дополнительный реестр только для этого режима. Обычная очередь, старые базы и
# просмотрщик схемы 15 не зависят от него. Связь сохраняется и после очистки журнала.
_REGISTRY = """
    CREATE TABLE IF NOT EXISTS dialogue_deliveries (
        delivery_id INTEGER PRIMARY KEY REFERENCES deliveries(id),
        job_id INTEGER NOT NULL UNIQUE REFERENCES judgments(job_id)
    )
"""


def _pending(outbox: Outbox, model: str) -> int | None:
    # Не берём чужие записи общей очереди, даже если их текст или Reel совпадают.
    row = outbox.db.execute(
        """SELECT d.id FROM dialogue_deliveries x
           JOIN deliveries d ON d.id=x.delivery_id
           JOIN judgments r ON r.job_id=x.job_id
           JOIN jobs j ON j.id=r.job_id AND j.reel_code=d.reel_code
           JOIN captures c ON c.id=r.capture_id AND c.show_id=d.show_id AND c.reel_code=d.reel_code
           JOIN preference_versions v ON v.id=r.version_id AND v.recipient_id=d.recipient_id
           WHERE d.recipient_id=? AND d.state='pending' AND d.available_at_ms<=?
             AND r.decision='подходит' AND r.interaction='dialogue'
             AND v.rules=(SELECT rules FROM preference_versions
                          WHERE recipient_id=d.recipient_id ORDER BY id DESC LIMIT 1)
             AND (v.rules=? OR (v.rules=? AND r.adult_flirt=1))
             AND json_extract(j.inputs,'$.model')=?
             AND NOT EXISTS (SELECT 1 FROM feedback_items f WHERE f.recipient_id=d.recipient_id
                             AND f.reel_code=d.reel_code)
           ORDER BY d.available_at_ms, d.id LIMIT 1""",
        (outbox.recipient, outbox.clock_ms(), ENGLISH_RULE_VERSION, INNUENDO_RULE_VERSION, model),
    ).fetchone()
    return int(row[0]) if row else None


def next_dialogue(outbox: Outbox, model: str, trial: str | None) -> int | None:
    """Один конкретный номер отправки. None никогда не означает всю очередь."""
    db, owner = outbox.db, outbox.recipient
    if not collection_enabled(db):
        return None
    require_active(db)
    db.execute(_REGISTRY)
    if pending := _pending(outbox, model):
        return pending
    db.execute("BEGIN")
    try:
        revision = _revision(db)
        available = set(available_feed_shows(db, owner))
        if not available or current_version(db, owner) is None:
            return None
        # Сверяем решение, входной пакет, модель, цитаты и кадры тем же способом,
        # что для дневной подборки. Дату подборки при этом не занимаем.
        version, approved, _ = _inputs(db, owner, model)
        checked = {
            row[0]
            for row in db.execute(
                """SELECT r.job_id FROM judgments r
                   JOIN jobs j ON j.id=r.job_id
                   JOIN runtime_calls q ON q.job_id=j.id AND q.claim_no=j.claim_no
                   JOIN preference_versions v ON v.id=r.version_id
                   WHERE r.version_id=? AND v.recipient_id=?
                     AND (v.rules=? OR (v.rules=? AND r.adult_flirt=1))
                     AND r.decision='подходит' AND r.interaction='dialogue'""",
                (version, owner, ENGLISH_RULE_VERSION, INNUENDO_RULE_VERSION),
            )
        }
        entries = [
            item.entry
            for show, item in approved.items()
            if show in available and item.job in checked
        ]
        if not entries:
            return None
        seen = _seen(db, owner)
    finally:
        db.execute("ROLLBACK")
    choice = select(entries, seen, 1)
    if not choice.shows:
        return None
    show = choice.shows[0]
    item = approved[show]
    with transaction(db):
        require_active(db)
        # За время сравнения кадров владелец мог открыть /review feed или сменить оценку.
        if _revision(db) != revision or show not in available_feed_shows(db, owner):
            return None
        delivery = outbox.enqueue(show, item.reason, trial=trial)
        db.execute(
            "INSERT INTO dialogue_deliveries(delivery_id, job_id) VALUES (?, ?)",
            (delivery.id, item.job),
        )
        return delivery.id
