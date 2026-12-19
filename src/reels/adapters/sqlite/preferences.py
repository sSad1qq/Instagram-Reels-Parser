"""Версии примеров и отбор по уже подготовленным материалам одного получателя."""

import json
import math
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path

from reels.adapters.artifacts import verify_file
from reels.adapters.sqlite.collector import manifest
from reels.adapters.sqlite.database import transaction
from reels.adapters.sqlite.feed import feed_state
from reels.adapters.sqlite.feedback import Feedback
from reels.adapters.sqlite.jobs import JobQueue
from reels.adapters.sqlite.media import request_speech, save_scene
from reels.application.collector import PreviewUnavailable
from reels.application.media import (
    CAPTION_VECTOR_SIZE,
    FEATURE_VERSION,
    FRAME_VECTOR_SIZE,
    SCENE_VECTOR_SIZE,
    SCENE_VERSION,
    unpack_vector,
)
from reels.application.probe import FRAME_COUNT
from reels.domain.feed import FeedPolicy
from reels.domain.preferences import (
    ENGLISH_RULES,
    FOCUSES,
    REVIEW_LIMIT,
    RULE_VERSION,
    Decision,
    Example,
    InteractionGuide,
    Signature,
    Vector,
    evaluate,
    exploration_index,
    interaction_guide,
)

# Подготовка завершена именно для исходного показа этого кода. Признаки примеров
# остаются пригодными после очистки. У нового кандидата нужны и сами файлы.
_PREPARED = """
    FROM captures c JOIN shows s ON s.id = c.show_id AND s.reel_code = c.reel_code
    JOIN jobs j ON j.id = c.job_id AND j.reel_code = c.reel_code AND j.stage = 'media'
        AND j.state = 'done' AND j.result_id = c.id
    JOIN media_features f ON f.capture_id = c.id AND f.version = ?
    LEFT JOIN scene_features v ON v.capture_id = c.id AND v.version = ?
"""

_UNSEEN = """
    NOT EXISTS (SELECT 1 FROM feedback_items i
                WHERE i.recipient_id = ? AND i.reel_code = c.reel_code)
    AND NOT EXISTS (SELECT 1 FROM deliveries d
                    WHERE d.recipient_id = ? AND d.reel_code = c.reel_code)
"""


def _vector(blob: bytes, size: int) -> Vector:
    if not isinstance(blob, bytes) or len(blob) != size * 4:
        raise ValueError("Неверный размер вектора")
    values = unpack_vector(blob)
    if not math.isclose(math.sumprod(values, values), 1.0, abs_tol=1e-5):
        raise ValueError("Нужен нормированный вектор")
    return values


def load_signature(
    db: sqlite3.Connection, key: str, caption: bytes | None = None, scene: bytes | None = None
) -> Signature | None:
    frames = db.execute(
        """SELECT vector FROM prepared_frames
           WHERE capture_id = ? ORDER BY time_ms, number""",
        (key,),
    ).fetchall()
    if len(frames) != FRAME_COUNT:
        return None
    scene_vector = None
    if scene is not None:
        try:
            scene_vector = _vector(scene, SCENE_VECTOR_SIZE)
        except ValueError:
            # Необязательный признак не отменяет проверенные шесть кадров.
            pass
    try:
        return Signature(
            tuple(_vector(frame[0], FRAME_VECTOR_SIZE) for frame in frames),
            _vector(caption, CAPTION_VECTOR_SIZE) if caption is not None else None,
            scene_vector,
        )
    except ValueError:
        # Повреждение признаков не является отрицательной оценкой.
        return None


@dataclass(frozen=True, repr=False)
class Profile:
    examples: list[Example]
    sources: list[tuple[str, int, str | None]]
    unavailable: int
    fingerprint: str
    version: int | None
    focus: str
    excluded: int

    @property
    def positives(self) -> int:
        return sum(example.positive for example in self.examples)


def _rules(focus: str) -> str:
    return ENGLISH_RULES.get(focus, RULE_VERSION)


def _focus(row: sqlite3.Row) -> str:
    # Английский разговор — вариант правила взаимодействия в той же схеме БД.
    if row["focus"] == "interaction":
        for focus, rules in ENGLISH_RULES.items():
            if row["rules"] == rules:
                return focus
    return str(row["focus"])


def _profile(db: sqlite3.Connection, owner: int, focus: str | None = None) -> Profile:
    rows = db.execute(
        """SELECT c.id, f.caption_vector, v.vector, a.event_id, a.content_signal, a.note"""
        + _PREPARED
        + """JOIN current_feedback a ON a.reel_code = c.reel_code
           WHERE a.recipient_id = ? AND a.has_capture = 1 AND a.content_signal IS NOT NULL
           AND NOT EXISTS (SELECT 1 FROM preference_exclusions z WHERE z.item_id = a.id)
           ORDER BY c.show_id""",
        (FEATURE_VERSION, SCENE_VERSION, owner),
    ).fetchall()
    examples = []
    sources = []
    scenes = []
    for row in rows:
        signature = load_signature(db, row["id"], row["caption_vector"], row["vector"])
        if signature is not None:
            examples.append(Example(row["id"], row["content_signal"] == 1, signature))
            sources.append((row["id"], row["event_id"], row["note"]))
            if signature.scene is not None:
                scenes.append((row["id"], sha256(row["vector"]).hexdigest()))
    total, excluded = db.execute(
        """SELECT count(*) FILTER (WHERE z.item_id IS NULL AND a.content_signal IS NOT NULL),
                  count(z.item_id) FROM current_feedback a
           LEFT JOIN preference_exclusions z ON z.item_id = a.id WHERE a.recipient_id = ?""",
        (owner,),
    ).fetchone()
    latest = db.execute(
        """SELECT id, fingerprint, focus, rules FROM preference_versions
           WHERE recipient_id = ? ORDER BY id DESC LIMIT 1""",
        (owner,),
    ).fetchone()
    if focus is None:
        focus = _focus(latest) if latest else "examples"
    encoded = json.dumps(
        [_rules(focus), FEATURE_VERSION, SCENE_VERSION, focus, sources, scenes],
        separators=(",", ":"),
    )
    fingerprint = sha256(encoded.encode()).hexdigest()
    version = latest["id"] if latest and latest["fingerprint"] == fingerprint else None
    return Profile(examples, sources, total - len(examples), fingerprint, version, focus, excluded)


def _save_version(db: sqlite3.Connection, owner: int, profile: Profile) -> int:
    if profile.version is not None:
        return profile.version
    version = db.execute(
        """INSERT INTO preference_versions(recipient_id, rules, features, fingerprint, focus)
           VALUES (?, ?, ?, ?, ?)""",
        (
            owner,
            _rules(profile.focus),
            FEATURE_VERSION,
            profile.fingerprint,
            "interaction" if profile.focus in ENGLISH_RULES else profile.focus,
        ),
    ).lastrowid
    assert version
    db.executemany(
        "INSERT INTO preference_examples(version_id, capture_id, event_id, note) VALUES (?,?,?,?)",
        ((version, *source) for source in profile.sources),
    )
    return version


def configure(
    db: sqlite3.Connection,
    owner: int,
    *,
    focus: str | None = None,
    exclude: int | None = None,
    include: int | None = None,
) -> int:
    """Меняем правила получателя без правок оценок, заданий и отправок."""
    if (focus is not None and focus not in FOCUSES) or (
        include is not None and exclude is not None
    ):
        raise ValueError("Неверные параметры отбора")
    with transaction(db):
        item = exclude if exclude is not None else include
        if item is not None:
            if not db.execute(
                "SELECT 1 FROM feedback_items WHERE recipient_id=? AND id=? AND origin='example'",
                (owner, item),
            ).fetchone():
                raise ValueError("Нет такого примера у владельца")
            if exclude is not None:
                db.execute(
                    "INSERT OR IGNORE INTO preference_exclusions(item_id) VALUES (?)", (item,)
                )
            else:
                db.execute("DELETE FROM preference_exclusions WHERE item_id=?", (item,))
        return _save_version(db, owner, _profile(db, owner, focus))


def prepare_scenes(
    db: sqlite3.Connection,
    owner: int,
    folder: Path,
    limit: int,
    compute: Callable[[tuple[Path, ...]], bytes | None],
) -> dict[str, int]:
    """Дополняем только пригодные примеры, не создавая заданий речи или оценки."""
    counts = {"prepared": 0, "missing": 0, "failed": 0}
    for example in _profile(db, owner).examples:
        if example.signature.scene is not None:
            continue
        if counts["prepared"] + counts["failed"] >= limit:
            break
        key = example.capture_id
        group, items = manifest(db, key)
        if group["files_state"] != "ready":
            counts["missing"] += 1
            continue
        try:
            frames = tuple(verify_file(folder, key, item) for item in items if item.number)
            vector = compute(frames)
            if vector is None:
                counts["failed"] += 1
                continue
            _vector(vector, SCENE_VECTOR_SIZE)
        except (OSError, ValueError):
            counts["failed"] += 1
            continue
        save_scene(db, key, vector)
        counts["prepared"] += 1
    return counts


def _waiting(db: sqlite3.Connection, owner: int) -> int:
    return int(
        db.execute(
            """SELECT count(*) FROM current_feedback
               WHERE recipient_id = ? AND origin = 'review' AND rating IS NULL""",
            (owner,),
        ).fetchone()[0]
    )


def manual_batch(db: sqlite3.Connection, owner: int) -> int:
    """В ручном режиме после первого «Халяль» новые ролики тоже идут на проверку."""
    with transaction(db):
        limit = REVIEW_LIMIT - _waiting(db, owner)
        if limit <= 0:
            return 0
        rows = db.execute(
            "SELECT c.show_id "
            + _PREPARED
            + " WHERE f.files_state = 'ready' AND "
            + _UNSEEN
            + " ORDER BY c.show_id LIMIT ?",
            (FEATURE_VERSION, SCENE_VERSION, owner, owner, limit),
        ).fetchall()
        feedback = Feedback(db, owner)
        for row in rows:
            feedback.request_review(row[0])
        return len(rows)


def _candidates(
    db: sqlite3.Connection, owner: int, version: int | None, limit: int
) -> tuple[list[tuple[str, int, Signature]], int]:
    candidates: list[tuple[str, int, Signature]] = []
    invalid = 0
    if limit <= 0:
        return candidates, invalid
    rows = db.execute(
        "SELECT c.id, c.show_id, f.caption_vector, v.vector "
        + _PREPARED
        + """WHERE f.files_state = 'ready'
           AND NOT EXISTS (SELECT 1 FROM preference_decisions p
                           WHERE p.version_id = ? AND p.capture_id = c.id)
           AND """
        + _UNSEEN
        + " ORDER BY c.show_id",
        (FEATURE_VERSION, SCENE_VERSION, version, owner, owner),
    )
    for row in rows:
        signature = load_signature(db, row["id"], row["caption_vector"], row["vector"])
        if signature is None:
            invalid += 1
            continue
        candidates.append((row["id"], row["show_id"], signature))
        if len(candidates) == limit:
            break
    return candidates, invalid


def _record(
    queue: JobQueue, owner: int, version: int, key: str, show: int, decision: Decision
) -> None:
    speech_id = None
    if decision.action == "select":
        speech_id = request_speech(queue, show).id
    elif decision.action == "review":
        Feedback(queue.db, owner).request_review(show)
    pos, neg = decision.positive, decision.negative
    queue.db.execute(
        """INSERT INTO preference_decisions
           (version_id, capture_id, action, reason, positive_id, positive_score,
            negative_id, negative_score, speech_job_id, scene_positive, scene_negative)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (
            version,
            key,
            decision.action,
            decision.reason,
            pos.capture_id if pos else None,
            pos.score if pos else None,
            neg.capture_id if neg else None,
            neg.score if neg else None,
            speech_id,
            decision.scene_positive,
            decision.scene_negative,
        ),
    )


def _summary(profile: Profile) -> dict[str, int]:
    return {
        "positive": profile.positives,
        "negative": len(profile.examples) - profile.positives,
        "unavailable": profile.unavailable,
        "excluded": profile.excluded,
        "scenes": sum(e.signature.scene is not None for e in profile.examples),
    }


def select_batch(
    queue: JobQueue, owner: int, limit: int, *, explore: bool = False
) -> dict[str, int]:
    """Сравнение без блокировки записи. Оценки могли измениться, пока шёл расчёт."""
    db = queue.db
    if db.in_transaction:
        raise RuntimeError("Отбор требует отдельной транзакции")
    revision = db.execute("PRAGMA data_version").fetchone()[0]
    profile = _profile(db, owner)
    if not profile.positives and profile.focus in ENGLISH_RULES:
        # При холодном старте обычный режим сразу создаёт карточки без проверки речи.
        limit = 0
    elif not profile.positives:
        limit = min(limit, REVIEW_LIMIT - _waiting(db, owner))
    candidates, invalid = _candidates(db, owner, profile.version, limit)
    decisions = [
        (key, show, evaluate(signature, profile.examples)) for key, show, signature in candidates
    ]
    if (
        explore
        and not db.execute(
            "SELECT 1 FROM preference_decisions WHERE version_id = ? AND reason = 'explore'",
            (profile.version,),
        ).fetchone()
    ):
        index = exploration_index([d for _, _, d in decisions])
        if index is not None:
            key, show, decision = decisions[index]
            decisions[index] = (key, show, replace(decision, action="review", reason="explore"))

    counts = {"select": 0, "skip": 0, "review": 0}
    with transaction(db):
        if db.execute("PRAGMA data_version").fetchone()[0] != revision:
            raise ValueError("Во время отбора база изменилась. Повторите команду")
        version = _save_version(db, owner, profile)
        for key, show, decision in decisions:
            _record(queue, owner, version, key, show, decision)
            counts[decision.action] += 1
    return {"version": version, **_summary(profile), **counts, "invalid": invalid}


def preferences_status(db: sqlite3.Connection, owner: int, limit: int) -> dict[str, object]:
    """Диагностика только действующей версии, без ссылок, заметок и текста подписей."""
    profile = _profile(db, owner)
    rows = db.execute(
        """SELECT c.show_id AS show, p.action, p.reason, f.files_state AS files,
                  a.show_id AS positive_show, p.positive_score,
                  b.show_id AS negative_show, p.negative_score, j.state AS speech,
                  p.scene_positive, p.scene_negative
           FROM preference_decisions p JOIN captures c ON c.id = p.capture_id
           JOIN media_features f ON f.capture_id = c.id
           LEFT JOIN captures a ON a.id = p.positive_id
           LEFT JOIN captures b ON b.id = p.negative_id
           LEFT JOIN jobs j ON j.id = p.speech_job_id
           WHERE p.version_id = ? ORDER BY c.show_id DESC LIMIT ?""",
        (profile.version, limit),
    )
    return {
        "version": profile.version,
        "focus": profile.focus,
        **_summary(profile),
        "waiting_review": _waiting(db, owner),
        "items": [dict(row) for row in rows],
    }


def current_version(db: sqlite3.Connection, owner: int) -> int | None:
    """Версия отбора с учётом исправлений, внесённых после последнего select."""
    return _profile(db, owner).version


def load_policy(db: sqlite3.Connection, owner: int) -> FeedPolicy:
    with transaction(db):
        examples = english_examples(db, owner)
        if examples is None:
            raise PreviewUnavailable(
                "Для адаптации нужен режим english-interaction или english-innuendo"
            )
        # Версия указывает только на активное правило и владельца. Свежие голоса
        # уже в examples. Готовность отбора для рассылки меняет только select.
        rule_id = db.execute(
            "SELECT max(id) FROM preference_versions WHERE recipient_id = ?", (owner,)
        ).fetchone()[0]
        skipped, cautious = feed_state(db, owner)
        return FeedPolicy(rule_id, examples, skipped, cautious)


def english_examples(db: sqlite3.Connection, owner: int) -> list[Example] | None:
    """Используем активное правило и после новой оценки до пересчёта версии."""
    row = db.execute(
        """SELECT focus, rules FROM preference_versions WHERE recipient_id = ?
           ORDER BY id DESC LIMIT 1""",
        (owner,),
    ).fetchone()
    if not row or _focus(row) not in ENGLISH_RULES:
        return None
    return _profile(db, owner).examples


def candidate_guide(db: sqlite3.Connection, owner: int, version: int) -> InteractionGuide | None:
    """Только утверждённые примеры из того же снимка, что и ближайшая пара."""
    focus = db.execute(
        "SELECT focus FROM preference_versions WHERE id = ? AND recipient_id = ?",
        (version, owner),
    ).fetchone()
    if not focus or focus[0] != "interaction":
        return None
    rows = db.execute(
        """SELECT x.note FROM preference_examples x
           JOIN feedback_events e ON e.id = x.event_id AND e.rating = 'yes'
           JOIN feedback_items i ON i.id = e.item_id
           WHERE x.version_id = ? AND i.recipient_id = ? AND x.note IS NOT NULL""",
        (version, owner),
    )
    return interaction_guide(row[0] for row in rows)


def candidate_examples(
    db: sqlite3.Connection, owner: int, version: int, show: int, *, for_digest: bool = False
) -> list[dict[str, object]]:
    """Контекст для оценки. Не выводить личные тексты в статус и журнал."""
    revision = db.execute("PRAGMA data_version").fetchone()[0]
    if for_digest and not db.in_transaction:
        raise RuntimeError("Для сверки подборки нужен единый снимок базы")
    # Подборка сверяет версию один раз на весь снимок. Перед вызовом модели
    # перепроверяем её для каждого показа, в том числе после внешнего запроса.
    if not for_digest and current_version(db, owner) != version:
        raise ValueError("Предпочтения изменились. Повторите отбор")
    rows = db.execute(
        """SELECT e.rating, e.reason, x.note, r.text AS custom_reason,
                  substr(s.caption, 1, 200) AS caption,
                  CASE WHEN x.capture_id = p.positive_id THEN p.positive_score
                       ELSE p.negative_score END AS score
           FROM preference_decisions p JOIN captures c ON c.id = p.capture_id
           JOIN media_features f ON f.capture_id = c.id
           JOIN preference_versions v ON v.id = p.version_id AND v.recipient_id = ?
           JOIN preference_examples x ON x.version_id = p.version_id
               AND x.capture_id IN (p.positive_id, p.negative_id)
           JOIN feedback_events e ON e.id = x.event_id
           LEFT JOIN feedback_reasons r ON r.event_id = e.id
           JOIN captures source ON source.id = x.capture_id
           JOIN shows s ON s.id = source.show_id
           WHERE p.version_id = ? AND c.show_id = ? AND p.action = 'select'
             AND (? OR f.files_state = 'ready') AND """
        + _UNSEEN
        + " ORDER BY e.rating = 'yes' DESC",
        (owner, version, show, for_digest, owner, owner),
    ).fetchall()
    if db.execute("PRAGMA data_version").fetchone()[0] != revision:
        raise ValueError("База изменилась во время чтения примеров. Повторите запрос")
    if not rows:
        raise ValueError("Нет действующего отбора с доступными кадрами для этого показа")
    examples = [dict(row) for row in rows]
    for example in examples:
        if example["custom_reason"] is None:
            # Сохраняем прежний отпечаток пакета без пользовательской причины.
            del example["custom_reason"]
        else:
            example["reason"] = "custom"
    return examples
