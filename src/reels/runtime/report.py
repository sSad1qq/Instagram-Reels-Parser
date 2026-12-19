"""Журнал одной проверки. После сверки остаётся только обезличенный отчёт."""

import json
import re
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from reels.application.probe import FRAME_COUNT, Media, Sample, Verdict, summary
from reels.domain.observation import Metric, Observation
from reels.domain.statistics import REACTIONS, Details, instant


def _write(path: Path, payload: object) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, default=datetime.isoformat) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def _sample(data: dict[str, Any]) -> Sample:
    data.pop("statistics", None)  # При чтении пересчитываем из исходных значений.
    if obs := data.get("observation"):
        obs["observed_at"] = datetime.fromisoformat(obs["observed_at"])
        obs["authors"] = tuple(obs["authors"])
        for name in ("views", *REACTIONS):
            if obs.get(name) is not None:
                obs[name] = Metric(**obs[name])
        data["observation"] = Observation(**obs)
    if extra := data.get("details"):
        if extra["profile_views"] is not None:
            extra["profile_views"] = Metric(**extra["profile_views"])
        for key in ("post_checked_at", "views_checked_at"):
            if extra[key]:
                extra[key] = datetime.fromisoformat(extra[key])
        data["details"] = Details(**extra)
    if data["media"]:
        data["media"] = Media(**data["media"])
    return Sample(**data)


def _statistics(row: Sample) -> dict[str, object]:
    """Числовой результат без ссылки, кода ролика, авторов и текста публикации."""
    obs = row.observation
    assert obs
    stats = row.statistics
    return {
        "position": row.position,
        "feed": {
            "observed_at": obs.observed_at,
            **{name: asdict(m) if (m := getattr(obs, name)) else None for name in REACTIONS},
        },
        "views": asdict(stats.views) if stats.views else None,
        "views_source": stats.views_source,
        "views_at": stats.views_at,
        "views_missing": row.details.views_reason if row.details else None,
        "published_at": instant(stats.published_at) or stats.published_at,
        "date_source": stats.date_source,
        "date_missing": row.details.post_reason if row.details else None,
        "percentages": stats.percentages,
        "views_per_hour": stats.views_per_hour,
    }


@dataclass
class Report:
    folder: Path
    samples: list[Sample] = field(default_factory=list)
    verdicts: dict[int, Verdict] = field(default_factory=dict)
    restart: bool | None = None
    status: str = "идёт проверка"

    @property
    def private(self) -> Path:
        return self.folder / "private"

    @classmethod
    def create(cls, root: Path) -> "Report":
        name = datetime.now(UTC).strftime("%Y%m%d-%H%M%S-") + uuid4().hex[:8]
        report = cls(root / "runs" / name)
        report.folder.mkdir(mode=0o700, parents=True)
        report.private.mkdir(mode=0o700)
        return report

    @classmethod
    def load(cls, root: Path, name: str) -> "Report":
        if not re.fullmatch(r"[0-9]{8}-[0-9]{6}-[a-f0-9]{8}", name):
            raise ValueError("Укажите идентификатор сеанса из вывода probe")
        report = cls(root / "runs" / name)
        if report.folder.is_symlink() or report.private.is_symlink():
            raise ValueError("Ожидается каталог проверки")
        path = report.private / "session.json"
        if not path.is_file():
            raise ValueError("Нет материалов для сверки. Возможно, они уже удалены.")
        data = json.loads(path.read_text(encoding="utf-8"))
        report.samples = [_sample(s) for s in data["samples"]]
        report.verdicts = {int(k): v for k, v in data["verdicts"].items()}
        report.restart, report.status = data["restart"], data["status"]
        if any(s.observation and s.observation.session_id != name for s in report.samples):
            raise ValueError("Показ из другой сессии")
        summary(report.samples, report.verdicts, report.restart)
        return report

    def append(self, sample: Sample, frames: list[bytes]) -> None:
        if sample.observation:
            if len(frames) != FRAME_COUNT or sample.observation.session_id != self.folder.name:
                raise ValueError("Нет записи из текущей сессии")
            for index, frame in enumerate(frames):
                (self.private / f"{sample.position:02}-{index}.jpg").write_bytes(frame)
        self.samples.append(sample)
        self.save()

    def supplement(self, sample: Sample, details: Details, evidence: dict[str, bytes]) -> None:
        if not sample.observation or not self.samples or self.samples[-1] != sample:
            raise ValueError("Результат не относится к последнему показу")
        expected = set()
        if details.profile_views:
            expected.add("views")
        if details.post_time:
            expected.add("date")
        if evidence.keys() != expected:
            raise ValueError("Нет подтверждения дополнительных данных")
        for key, image in evidence.items():
            (self.private / f"{sample.position:02}-{key}.jpg").write_bytes(image)
        self.samples[-1] = replace(sample, details=details)
        self.save()

    def save(self) -> dict[str, object]:
        result = summary(self.samples, self.verdicts, self.restart)
        result["status"] = self.status
        _write(
            self.private / "session.json",
            {
                "samples": [
                    {**asdict(s), "statistics": asdict(s.statistics) if s.observation else None}
                    for s in self.samples
                ],
                "verdicts": self.verdicts,
                "restart": self.restart,
                "status": self.status,
            },
        )
        _write(self.folder / "report.json", result)
        return result

    def purge(self) -> None:
        if any(s.observation and s.position not in self.verdicts for s in self.samples):
            raise ValueError("Остались непроверенные показы")
        # Оставляем на Mac только проверенные числа в порядке показа.
        if any(s.details for s in self.samples):
            rows = [
                _statistics(s)
                for s in self.samples
                if s.observation and self.verdicts[s.position] == "correct"
            ]
            _write(self.folder / "statistics.json", {"schema_version": 1, "rows": rows})
        # Удаляем только созданные проверкой файлы, не профиль и не чужие каталоги.
        for path in self.private.iterdir():
            if re.fullmatch(r"[0-9]{2}-(?:[0-9]|date|views)\.jpg|session\.(json|tmp)", path.name):
                path.unlink()
        self.private.rmdir()
