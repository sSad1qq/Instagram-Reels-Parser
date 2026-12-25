"""Оценка привязана к исходному показу, версии предпочтений и проверяемым материалам."""

import json
import sqlite3
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path

from reels.adapters.artifacts import verify_file
from reels.adapters.codex.contract import validate
from reels.adapters.instagram.fields import reel_code
from reels.adapters.sqlite.collector import artifacts, manifest
from reels.adapters.sqlite.database import transaction
from reels.adapters.sqlite.feedback import Feedback
from reels.adapters.sqlite.jobs import JobQueue
from reels.adapters.sqlite.preferences import candidate_examples, candidate_guide, current_version
from reels.application.jobs import Job, JobSpec, Lease
from reels.application.judge import ANALYSIS_VERSION, Candidate, InvalidAnswer, Verdict
from reels.application.media import SPEECH_VERSION, InvalidCapture, Segment, Transcript, speech_spec
from reels.application.probe import FRAME_COUNT
from reels.domain.preferences import ENGLISH_RULES, INNUENDO_RULE_VERSION

# При нехватке речи этап завершается локально, без вымышленного ответа Codex.
WAITING_JUDGMENTS = """
    SELECT a.* FROM judge_candidates a
    WHERE NOT EXISTS (SELECT 1 FROM judgments r WHERE r.capture_id = a.capture_id
                      AND r.version_id = a.version_id)
      AND NOT EXISTS (SELECT 1 FROM jobs j WHERE j.stage='judge' AND j.state='done'
                      AND j.reel_code=a.reel_code AND j.result_id='insufficient_speech'
                      AND json_extract(j.inputs,'$.preferences')=CAST(a.version_id AS TEXT)
                      AND json_extract(j.inputs,'$.speech')=CAST(a.speech_job_id AS TEXT))
"""


class Stale(Exception):
    """Отбор устарел, ролик уже оценён вручную или изменились материалы."""


def targets(queue: JobQueue, owner: int, show: int | None) -> list[tuple[int, int]]:
    db = queue.db
    version = current_version(db, owner)
    if version is None:
        raise ValueError("Нет актуальной версии предпочтений. Повторите preferences select")
    queue.recover_expired()
    # Отложенные повторы для прошлых версий не должны навсегда задерживать очистку.
    with transaction(db):
        db.execute(
            """UPDATE jobs SET state='done', result_id='superseded', reason=NULL,
                      available_at_ms=NULL
               WHERE stage='judge' AND state IN ('pending','review','needs_capture')
                 AND CAST(json_extract(inputs, '$.preferences') AS INTEGER) IN (
                     SELECT id FROM preference_versions WHERE recipient_id = ?)
                 AND NOT EXISTS (SELECT 1 FROM judge_candidates a
                     WHERE a.version_id = json_extract(jobs.inputs, '$.preferences')
                       AND a.capture_id = json_extract(jobs.inputs, '$.capture'))""",
            (owner,),
        )
    # При ограниченном числе вызовов сначала проверяем самые явные совпадения.
    rows = db.execute(
        """SELECT a.version_id, a.show_id FROM judge_candidates a
           JOIN preference_decisions p ON p.version_id=a.version_id AND p.capture_id=a.capture_id
           WHERE a.recipient_id = ? AND a.version_id = ? AND a.speech_version = ?
             AND (? IS NULL OR a.show_id = ?)
           ORDER BY round(p.scene_positive - p.scene_negative, 6) DESC, a.show_id""",
        (owner, version, SPEECH_VERSION, show, show),
    )
    return [(v, s) for v, s in rows]


def _speech(row: sqlite3.Row) -> Transcript:
    try:
        parts = json.loads(row["segments"])
        if not isinstance(parts, list) or bool(parts) != (row["status"] == "speech"):
            raise ValueError
        segments = tuple(Segment(**part) for part in parts)
        for part in segments:
            if (
                type(part.start_ms) is not int
                or type(part.end_ms) is not int
                or not 0 <= part.start_ms < part.end_ms
                or not isinstance(part.text, str)
                or not part.text.strip()
            ):
                raise ValueError
        return Transcript(row["status"], segments)
    except (ValueError, TypeError, RecursionError):
        raise ValueError("Повреждена расшифровка") from None


def request_judgment(queue: JobQueue, spec: JobSpec) -> Job:
    """Дополнение счётчиков меняет пакет даже без смены версии предпочтений."""
    db = queue.db
    with transaction(db):
        job = queue.enqueue(spec)
        db.execute(
            """UPDATE jobs SET state='done', result_id='superseded', reason=NULL,
                      available_at_ms=NULL
               WHERE stage='judge' AND reel_code=?
                 AND state IN ('pending','review','needs_capture')
                 AND json_extract(inputs,'$.preferences')=?
                 AND json_extract(inputs,'$.packet') != ?""",
            (spec.reel_code, spec.inputs["preferences"], spec.inputs["packet"]),
        )
        if job.result_id == "superseded":
            # Входы вернулись к прежнему состоянию, но готовой оценки у задания нет.
            db.execute(
                """UPDATE jobs SET state='pending', result_id=NULL, attempts=0,
                          available_at_ms=? WHERE id=?""",
                (queue.clock_ms(), job.id),
            )
            return queue.get(job.id)
        return job


def checked_verdict(
    db: sqlite3.Connection, spec: JobSpec, candidate: Candidate, version: int, decision: str
) -> tuple[int, Verdict]:
    """Перед действием сверяем сохранённое решение с исходным пакетом."""
    inputs = spec.encoded_inputs()
    # Номер последнего задания не определяет актуальность. Пакет мог измениться и вернуться.
    saved = db.execute(
        """SELECT r.* FROM jobs j JOIN judgments r ON r.job_id = j.id
           JOIN judge_calls l ON l.job_id = j.id AND l.claim_no = j.claim_no
           WHERE j.stage = 'judge' AND j.reel_code = ? AND j.input_hash = ? AND j.inputs = ?
             AND j.state = 'done' AND j.result_id = CAST(j.id AS TEXT) AND l.outcome = 'accepted'
             AND r.version_id = ? AND r.capture_id = ? AND r.decision = ?""",
        (
            spec.reel_code,
            sha256(inputs.encode()).hexdigest(),
            inputs,
            version,
            spec.inputs["capture"],
            decision,
        ),
    ).fetchone()
    if not saved:
        raise Stale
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
    return int(saved["job_id"]), verdict


def has_saved_verdict(db: sqlite3.Connection, owner: int, show: int, model: str) -> bool:
    """После ручной проверки или очистки файлы для повтора уже не нужны."""
    return (
        db.execute(
            """SELECT 1 FROM judgments r JOIN jobs j ON j.id = r.job_id
           JOIN captures c ON c.id = r.capture_id
           WHERE r.version_id = ? AND c.show_id = ?
             AND json_extract(j.inputs, '$.analysis') = ?
             AND json_extract(j.inputs, '$.model') = ?""",
            (current_version(db, owner), show, ANALYSIS_VERSION, model),
        ).fetchone()
        is not None
    )


def load_candidate(
    db: sqlite3.Connection,
    owner: int,
    version: int,
    show: int,
    model: str,
    *,
    for_digest: bool = False,
) -> tuple[JobSpec, Candidate]:
    """Восстанавливаем тот же пакет по реестру даже после плановой очистки файлов."""
    row = db.execute(
        """SELECT a.*, t.status, t.segments, s.caption, s.source_url, j.inputs, j.input_hash,
                  v.rules
           FROM evaluation_inputs a JOIN shows s ON s.id = a.show_id AND s.reel_code = a.reel_code
           JOIN preference_versions v ON v.id = a.version_id
           JOIN transcripts t ON t.job_id = a.speech_job_id
           JOIN jobs j ON j.id = t.job_id
           WHERE a.recipient_id = ? AND a.version_id = ? AND a.show_id = ?
             AND a.speech_version = ? AND (? OR a.files_state = 'ready')""",
        (owner, version, show, SPEECH_VERSION, for_digest),
    ).fetchone()
    if not row:
        raise Stale
    key, code = row["capture_id"], row["reel_code"]
    if (
        reel_code(row["source_url"]) != code
        or speech_spec(code, key).encoded_inputs() != row["inputs"]
        or sha256(row["inputs"].encode()).hexdigest() != row["input_hash"]
    ):
        raise ValueError("Нарушена привязка показа или расшифровки")
    try:
        examples = candidate_examples(db, owner, version, show, for_digest=for_digest)
    except ValueError:
        raise Stale from None
    metrics = db.execute(
        """SELECT field, value, rounded, source, measured_at FROM measurements
           WHERE show_id = ? ORDER BY field, measured_at""",
        (show,),
    )
    frames = sorted(
        (f for f in artifacts(db, key) if f.number), key=lambda f: (f.time_ms, f.number)
    )
    candidate = Candidate(
        code,
        tuple(frames),
        _speech(row),
        row["caption"],
        [dict(m) for m in metrics],
        examples,
        candidate_guide(db, owner, version),
        english_only=row["rules"] in ENGLISH_RULES.values(),
        require_innuendo=row["rules"] == INNUENDO_RULE_VERSION,
    )
    return candidate.spec(key, version, row["speech_job_id"], model), candidate


def read_images(
    db: sqlite3.Connection, folder: Path, spec: JobSpec, candidate: Candidate
) -> tuple[bytes, ...]:
    key = spec.inputs["capture"]
    try:
        group, _ = manifest(db, key)
        if (
            group["files_state"] != "ready"
            or group["reel_code"] != spec.reel_code
            or len(candidate.frames) != FRAME_COUNT
        ):
            raise InvalidCapture
        images = []
        for frame in candidate.frames:
            data = verify_file(folder, key, frame).read_bytes()
            if sha256(data).hexdigest() != frame.checksum:
                raise InvalidCapture
            images.append(data)
        return tuple(images)
    except (OSError, ValueError):
        raise InvalidCapture from None


def record_call(queue: JobQueue, lease: Lease, outcome: str, elapsed_ms: int) -> None:
    queue.db.execute(
        "INSERT INTO judge_calls(job_id, claim_no, elapsed_ms, outcome) VALUES (?,?,?,?)",
        (lease.job_id, lease.number, elapsed_ms, outcome),
    )


def save_verdict(
    queue: JobQueue, lease: Lease, owner: int, show: int, verdict: Verdict, elapsed_ms: int
) -> None:
    db = queue.db
    inputs = lease.spec.inputs
    version = int(inputs["preferences"])
    # Перечитываем примеры после внешнего вызова, не удерживая блокировку записи.
    revision = db.execute("PRAGMA data_version").fetchone()[0]
    spec, candidate = load_candidate(db, owner, version, show, inputs["model"])
    if spec != lease.spec or verdict.reel_code != spec.reel_code:
        raise Stale
    result = asdict(verdict)
    with transaction(db):
        if db.execute("PRAGMA data_version").fetchone()[0] != revision:
            raise Stale
        queue.complete(lease, str(lease.job_id))
        db.execute(
            """INSERT INTO judgments(job_id, version_id, capture_id, decision, reason,
                                     frames, quotes, missing, interaction, adult_flirt)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (
                lease.job_id,
                version,
                inputs["capture"],
                verdict.decision,
                verdict.reason,
                *(
                    json.dumps(result[k], ensure_ascii=False)
                    for k in ("frames", "quotes", "missing")
                ),
                result.get("interaction"),
                result.get("adult_flirt"),
            ),
        )
        # В строгом режиме спорный результат остаётся в истории judge.
        if verdict.decision == "на проверку" and not candidate.english_only:
            Feedback(db, owner).request_review(show)
        record_call(queue, lease, "accepted", elapsed_ms)
        queue.resume("judge")


def judge_status(db: sqlite3.Connection, owner: int, limit: int) -> dict[str, object]:
    version = current_version(db, owner)
    rows = db.execute(
        """SELECT c.show_id AS show, f.files_state AS files, s.state AS speech,
                  t.status AS audio, json_extract(j.inputs,'$.model') AS model,
                  j.id AS job, j.state, j.attempts, j.reason AS error, r.decision,
                  CASE WHEN j.result_id='insufficient_speech' THEN j.result_id END AS local_skip,
                  (a.capture_id IS NOT NULL
                   AND j.result_id IS NOT 'insufficient_speech') AS eligible
           FROM preference_decisions p JOIN captures c ON c.id = p.capture_id
           JOIN media_features f ON f.capture_id = c.id
           JOIN jobs s ON s.id = p.speech_job_id
           LEFT JOIN transcripts t ON t.job_id = s.id AND t.capture_id = c.id
           LEFT JOIN judge_candidates a ON a.version_id = p.version_id AND a.capture_id = c.id
           LEFT JOIN jobs j ON j.id = (
               SELECT max(k.id) FROM jobs k WHERE k.reel_code = c.reel_code AND k.stage='judge'
               AND json_extract(k.inputs, '$.preferences') = CAST(p.version_id AS TEXT))
           LEFT JOIN judgments r ON r.job_id = j.id
           WHERE p.version_id = ? AND p.action = 'select' ORDER BY c.show_id DESC LIMIT ?""",
        (version, limit),
    ).fetchall()
    counts = db.execute(
        """SELECT outcome, count(*) FROM judge_calls l JOIN jobs j ON j.id = l.job_id
           JOIN preference_versions v ON v.id = json_extract(j.inputs,'$.preferences')
           WHERE v.recipient_id = ? GROUP BY outcome""",
        (owner,),
    )
    return {
        "version": version,
        "pause": JobQueue(db).pause_reason("judge"),
        "calls": dict(counts),
        "items": [dict(row) for row in rows],
    }


def inspect_verdict(db: sqlite3.Connection, owner: int, show: int) -> dict[str, object]:
    row = db.execute(
        """SELECT r.*, c.reel_code, json_extract(j.inputs, '$.model') AS model, l.elapsed_ms
           FROM judgments r JOIN preference_versions v ON v.id = r.version_id
           JOIN captures c ON c.id = r.capture_id JOIN jobs j ON j.id = r.job_id
           JOIN judge_calls l ON l.job_id = j.id AND l.claim_no = j.claim_no
           WHERE v.recipient_id = ? AND c.show_id = ? ORDER BY r.job_id DESC LIMIT 1""",
        (owner, show),
    ).fetchone()
    if not row:
        raise ValueError("Для этого показа пока нет проверенной оценки")
    result = dict(row)
    del result["capture_id"]
    for field in ("frames", "quotes", "missing"):
        result[field] = json.loads(result[field])
    return {"show": show, "current": current_version(db, owner) == row["version_id"], **result}
