"""Сверка готовых оценок и атомарная запись дневной подборки в журнал отправок."""

import json
import sqlite3
from dataclasses import dataclass
from datetime import date
from hashlib import sha256

from reels.adapters.codex.contract import validate
from reels.adapters.instagram.fields import reel_url
from reels.adapters.sqlite.database import transaction
from reels.adapters.sqlite.judge import Stale, load_candidate
from reels.adapters.sqlite.outbox import Outbox
from reels.adapters.sqlite.preferences import current_version, load_signature
from reels.adapters.sqlite.storage import load_sample
from reels.application.judge import (
    ANALYSIS_VERSION,
    MODEL,
    Candidate,
    InteractionVerdict,
    InvalidAnswer,
    check_model,
)
from reels.application.media import FEATURE_VERSION
from reels.domain.digest import (
    DEFAULT_LIMIT,
    RULE_VERSION,
    Counter,
    Entry,
    Frames,
    Selection,
    select,
)
from reels.domain.preferences import ENGLISH_RULES
from reels.domain.preferences import RULE_VERSION as PREFERENCE_RULES
from reels.domain.statistics import instant


@dataclass(frozen=True)
class _Approved:
    entry: Entry
    job: int
    reason: str


def _counters(candidate: Candidate, published_at: str | None) -> dict[str, Counter]:
    published = instant(published_at)
    result: dict[str, Counter] = {}
    if published is not None:
        for metric in candidate.metrics:
            measured = instant(str(metric["measured_at"]))
            value = metric["value"]
            if measured and measured > published and type(value) is int:
                result[str(metric["field"])] = Counter(
                    value, (measured - published).total_seconds()
                )
    return result


def _approved(
    db: sqlite3.Connection, owner: int, version: int, model: str, row: sqlite3.Row
) -> _Approved:
    show = row["show_id"]
    spec, candidate = load_candidate(db, owner, version, show, model, for_digest=True)
    reel_url(spec.reel_code)
    inputs = spec.encoded_inputs()
    # Номер последнего задания не определяет актуальность. Пакет мог измениться и вернуться.
    saved = db.execute(
        """SELECT r.* FROM jobs j JOIN judgments r ON r.job_id = j.id
           JOIN judge_calls l ON l.job_id = j.id AND l.claim_no = j.claim_no
           WHERE j.stage = 'judge' AND j.reel_code = ? AND j.input_hash = ? AND j.inputs = ?
             AND j.state = 'done' AND j.result_id = CAST(j.id AS TEXT) AND l.outcome = 'accepted'
             AND r.version_id = ? AND r.capture_id = ? AND r.decision = 'подходит'""",
        (spec.reel_code, sha256(inputs.encode()).hexdigest(), inputs, version, row["capture_id"]),
    ).fetchone()
    if not saved:
        raise Stale
    # Ещё раз проверяем подтверждения и текст перед подготовкой карточки.
    response: dict[str, object] = {
        "reel_code": spec.reel_code,
        "decision": saved["decision"],
        "reason": saved["reason"],
        **{key: json.loads(saved[key]) for key in ("frames", "quotes", "missing")},
    }
    if saved["interaction"] is not None or saved["adult_flirt"] is not None:
        if saved["adult_flirt"] not in (0, 1):
            raise InvalidAnswer
        response.update(interaction=saved["interaction"], adult_flirt=bool(saved["adult_flirt"]))
    verdict = validate(json.dumps(response, ensure_ascii=False).encode(), candidate, stored=True)
    signature = load_signature(db, row["capture_id"])
    if signature is None:
        raise Stale
    sample = load_sample(db, row["session_id"], row["position"])
    if not sample or not sample.observation or sample.observation.reel_code != spec.reel_code:
        raise Stale
    entry = Entry(
        show,
        row["positive_id"],
        row["scene_positive"] if row["scene_positive"] is not None else row["positive_score"],
        signature.frames,
        _counters(candidate, sample.statistics.published_at),
        isinstance(verdict, InteractionVerdict) and verdict.adult_flirt,
    )
    return _Approved(entry, saved["job_id"], verdict.reason)


def _seen(db: sqlite3.Connection, owner: int) -> dict[int, Frames]:
    """Учитываем и другие коды уже знакомых роликов, в том числе после очистки."""
    rows = db.execute(
        """SELECT c.id, c.show_id FROM captures c JOIN media_features f ON f.capture_id = c.id
           WHERE f.version = ? AND c.reel_code IN (
               SELECT reel_code FROM deliveries WHERE recipient_id = ?
               UNION SELECT reel_code FROM current_feedback WHERE recipient_id = ?
                   AND (origin = 'example' OR rating IS NOT NULL)
           ) ORDER BY c.show_id""",
        (FEATURE_VERSION, owner, owner),
    )
    return {
        show: signature.frames
        for key, show in rows
        if (signature := load_signature(db, key)) is not None
    }


def _inputs(
    db: sqlite3.Connection, owner: int, model: str
) -> tuple[int, dict[int, _Approved], int]:
    version = current_version(db, owner)
    if (
        version is None
        or not db.execute(
            """SELECT 1 FROM preference_versions
               WHERE id = ? AND rules IN (?, ?, ?) AND features = ?""",
            (version, PREFERENCE_RULES, *ENGLISH_RULES.values(), FEATURE_VERSION),
        ).fetchone()
    ):
        raise ValueError("Нет актуальной версии предпочтений. Повторите preferences select")
    rows = db.execute(
        """SELECT a.show_id, a.capture_id, s.session_id, s.position,
                  p.positive_id, p.positive_score, p.scene_positive
           FROM evaluation_inputs a JOIN shows s ON s.id = a.show_id
           JOIN preference_decisions p ON p.version_id = a.version_id
                AND p.capture_id = a.capture_id
           JOIN media_features f ON f.capture_id = a.capture_id
           JOIN captures c ON c.id = a.capture_id JOIN jobs m ON m.id = c.job_id
           WHERE a.version_id = ? AND a.recipient_id = ? AND f.version = ?
             AND m.stage = 'media' AND m.state = 'done' AND m.result_id = c.id
             AND m.reel_code = c.reel_code
             AND EXISTS (SELECT 1 FROM judgments r WHERE r.version_id = a.version_id
                         AND r.capture_id = a.capture_id AND r.decision = 'подходит')
             AND NOT EXISTS (
                 SELECT 1 FROM judgments old JOIN digest_items i ON i.job_id = old.job_id
                 JOIN digests d ON d.id = i.digest_id
                 WHERE old.version_id = a.version_id AND old.capture_id = a.capture_id
                   AND i.duplicate_of IS NOT NULL AND d.rules = ?)
           ORDER BY a.show_id""",
        (version, owner, FEATURE_VERSION, RULE_VERSION),
    )
    approved = {}
    stale = 0
    for row in rows:
        try:
            approved[row["show_id"]] = _approved(db, owner, version, model, row)
        except (Stale, InvalidAnswer, ValueError, RecursionError):
            stale += 1
    return version, approved, stale


def saved_digest(db: sqlite3.Connection, owner: int, day: date) -> dict[str, object] | None:
    header = db.execute(
        """SELECT id, day, version_id AS version, rules, analysis, model, size_limit AS 'limit',
                  eligible, stale FROM digests WHERE recipient_id = ? AND day = ?""",
        (owner, day.isoformat()),
    ).fetchone()
    if not header:
        return None
    rows = db.execute(
        """SELECT i.position, c.show_id AS show, i.job_id AS job, i.delivery_id AS delivery,
                  d.state, i.duplicate_of
           FROM digest_items i JOIN judgments r ON r.job_id = i.job_id
           JOIN captures c ON c.id = r.capture_id LEFT JOIN deliveries d ON d.id = i.delivery_id
           WHERE i.digest_id = ? ORDER BY i.position, c.show_id""",
        (header["id"],),
    )
    items, copies = [], []
    for row in rows:
        entry = dict(row)
        duplicate = entry.pop("duplicate_of")
        if duplicate is None:
            items.append(entry)
        else:
            copies.append({"show": entry["show"], "of": duplicate})
    return {**dict(header), "saved": True, "items": items, "copies": copies}


def _revision(db: sqlite3.Connection) -> tuple[int, int]:
    return db.execute("PRAGMA data_version").fetchone()[0], db.total_changes


def _save(
    outbox: Outbox,
    header: dict[str, object],
    approved: dict[int, _Approved],
    selection: Selection,
    trial: str | None,
) -> None:
    db = outbox.db
    digest_id = db.execute(
        """INSERT INTO digests
           (recipient_id, day, version_id, rules, analysis, model, size_limit, eligible, stale)
           VALUES (:recipient, :day, :version, :rules, :analysis, :model,
                   :limit, :eligible, :stale)""",
        {"recipient": outbox.recipient, **header},
    ).lastrowid
    for position, show in enumerate(selection.shows, 1):
        item = approved[show]
        delivery = outbox.enqueue(show, item.reason, trial=trial)
        db.execute(
            """INSERT INTO digest_items(digest_id, job_id, position, delivery_id)
               VALUES (?, ?, ?, ?)""",
            (digest_id, item.job, position, delivery.id),
        )
    db.executemany(
        "INSERT INTO digest_items(digest_id, job_id, duplicate_of) VALUES (?, ?, ?)",
        ((digest_id, approved[show].job, original) for show, original in selection.copies.items()),
    )


def daily_digest(
    db: sqlite3.Connection,
    owner: int,
    day: date,
    *,
    limit: int = DEFAULT_LIMIT,
    model: str = MODEL,
    trial: str | None = None,
    save: bool = False,
) -> dict[str, object]:
    """Один день получателя. Предпросмотр работает и на подключении только для чтения."""
    if db.in_transaction:
        raise RuntimeError("Для формирования подборки нужна отдельная транзакция")
    check_model(model)
    outbox = Outbox(db, owner)
    db.execute("BEGIN")
    try:
        revision = _revision(db)
        if saved := saved_digest(db, owner, day):
            return saved
        version, approved, stale = _inputs(db, owner, model)
        seen = _seen(db, owner) if approved else {}
    finally:
        db.execute("ROLLBACK")

    # Сравнение кадров не задерживает запись результатов сбора и оценок владельца.
    selection = select([item.entry for item in approved.values()], seen, limit)
    header: dict[str, object] = {
        "day": day.isoformat(),
        "version": version,
        "rules": RULE_VERSION,
        "analysis": ANALYSIS_VERSION,
        "model": model,
        "limit": limit,
        "eligible": len(approved),
        "stale": stale,
    }
    if not save:
        return {
            **header,
            "saved": False,
            "items": [
                {"position": i, "show": show, "job": approved[show].job}
                for i, show in enumerate(selection.shows, 1)
            ],
            "copies": [
                {"show": show, "of": original}
                for show, original in sorted(selection.copies.items())
            ],
        }
    with transaction(db):
        if saved := saved_digest(db, owner, day):
            return saved
        if revision != _revision(db):
            raise ValueError("Во время формирования подборки база изменилась. Повторите команду")
        _save(outbox, header, approved, selection, trial)
        result = saved_digest(db, owner, day)
        assert result is not None
        return result
