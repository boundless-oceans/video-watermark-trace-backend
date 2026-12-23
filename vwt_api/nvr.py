"""Local operator prototype for importing whole NVR segments into the recording library."""

import argparse
import json
import shutil
import sqlite3
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO, Iterable, Protocol
from uuid import uuid4

from . import recordings
from .config import load_settings


@dataclass(frozen=True)
class Segment:
    channel: str
    start: datetime
    end: datetime

    def __post_init__(self):
        if not self.channel or self.channel != self.channel.strip() or len(self.channel) > 80 or not self.channel.isprintable():
            raise ValueError("Invalid channel")
        if self.start.utcoffset() is None or self.end.utcoffset() is None:
            raise ValueError("Time zone required")
        if self.start.astimezone(timezone.utc) >= self.end.astimezone(timezone.utc):
            raise ValueError("Invalid time range")


def search_result(query: Segment, segments: Iterable[Segment]) -> dict:
    """Return whole intersecting segments, without any vendor-specific metadata."""
    def utc(value):
        return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")

    items = []
    for segment in sorted(set(segments), key=lambda s: (s.start, s.end)):
        if segment.channel != query.channel:
            raise ValueError("Wrong recording track")
        if segment.start < query.end and segment.end > query.start:
            items.append({"start": utc(segment.start), "end": utc(segment.end)})
    return {"status": "search_complete", "track": query.channel, "items": items}


class Recorder(Protocol):
    def search(self, query: Segment) -> list[Segment]: ...

    def download(self, segment: Segment, target: BinaryIO) -> int:
        """Return the expected byte count only after successful transfer."""
        ...


class FixtureRecorder:
    """A trusted local manifest supplies the channel names and actual clip boundaries."""

    def __init__(self, data_dir: Path, manifest: Path):
        self.data_dir = data_dir
        self.root = manifest.absolute().parent
        self.files = {}
        rows = json.loads(manifest.read_text(encoding="utf-8-sig"))
        if not isinstance(rows, list):
            raise ValueError("Expected a list of segments")
        for row in rows:
            if not isinstance(row, dict) or not all(isinstance(row.get(key), str)
                                                    for key in ("channel", "start", "end", "file")):
                raise ValueError("Invalid segment")
            segment = _segment(row["channel"], row["start"], row["end"])
            name = row["file"]
            if segment in self.files or not name.lower().endswith(".mp4"):
                raise ValueError("Duplicate segment or unsupported fixture")
            self.files[segment] = name

    def search(self, query):
        return sorted((s for s in self.files if s.channel == query.channel
                       and s.start < query.end and s.end > query.start), key=lambda s: s.start)

    def download(self, segment, target):
        with recordings._checked_source(self.data_dir, self.root, self.files[segment]) as (source, _):
            expected = source.seek(0, 2)
            source.seek(0)
            shutil.copyfileobj(source, target)
            return expected


def import_segment(recorder: Recorder, query: Segment, data_dir: Path, root: Path, *,
                   camera_id: str | None = None, origin: str | None = None) -> recordings.Recording:
    if recorder.search(query).count(query) != 1:
        raise ValueError("Select exactly one complete segment")
    root = recordings.validate_recordings_root(data_dir, root)
    output = root / f"nvr-{uuid4().hex}.mp4"
    stream = output.open("xb")
    try:
        with stream:
            expected = recorder.download(query, stream)
        if expected <= 0 or output.stat().st_size != expected:
            raise ValueError("Incomplete download")
        camera = query.channel if camera_id is None else camera_id
        source = (origin, query.channel) if origin is not None else None
        return recordings.register_recording(data_dir, root, output.name, camera, query.start, query.end,
                                             nvr_source=source)
    except BaseException:
        output.unlink(missing_ok=True)
        raise


def _segment(channel, start, end):
    def timestamp(text):
        return datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)

    return Segment(channel, timestamp(start), timestamp(end))


def main(argv=None):
    parser = argparse.ArgumentParser(description="使用本地 MP4 清单模拟 NVR，按通道和带时区时段查询或导入。")
    parser.add_argument("action", choices=["search", "import"])
    parser.add_argument("manifest", type=Path)
    for name in ("channel", "start", "end"):
        parser.add_argument("--" + name, required=True)
    args = parser.parse_args(argv)
    try:
        settings = load_settings()
        recorder = FixtureRecorder(settings.data_dir, args.manifest)
        query = _segment(args.channel, args.start, args.end)
        if args.action == "search":
            result = {"items": [{"channel": s.channel, "start": s.start.isoformat(), "end": s.end.isoformat()}
                                for s in recorder.search(query)]}
        else:
            if settings.recordings_root is None:
                parser.error("请先配置 recordings_root")
            recordings.initialize_recordings(settings.data_dir)
            entry = import_segment(recorder, query, settings.data_dir, settings.recordings_root)
            result = {"recording_id": entry.recording_id, "camera_id": entry.camera_id,
                      "starts_at": entry.starts_at.isoformat(), "ends_at": entry.ends_at.isoformat()}
    except (ValueError, OSError, OverflowError, sqlite3.Error):
        print("请检查清单、相对路径和时区。导入须使用查询结果中的完整时段，并确认文件和录像库可用。", file=sys.stderr)
        return 1
    print(json.dumps({"source": "fixture", **result}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
