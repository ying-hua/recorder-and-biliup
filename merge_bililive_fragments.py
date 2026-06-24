#!/usr/bin/env python3
"""Losslessly merge BililiveRecorder FLV fragments and matching XML files."""

from __future__ import annotations

import argparse
import copy
import dataclasses
import datetime as dt
import json
import os
import re
import shutil
import struct
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import BinaryIO, Iterable, Sequence


DEFAULT_SOURCE = Path("/var/lib/bililive-recorder/3589638-像素范")
EVENT_TAGS = {"d", "gift", "sc", "guard"}
FILENAME_RE = re.compile(
    r"^\S+?-(?P<room>\d+)-(?P<date>\d{8})-(?P<time>\d{6})-"
    r"(?P<millis>\d{3})-(?P<title>.*)\.flv$"
)
COPY_BUFFER = 1024 * 1024


class MergeError(RuntimeError):
    pass


@dataclasses.dataclass(frozen=True)
class FlvInfo:
    header_size: int
    duration_ms: int
    tag_count: int
    script_tag_bytes: int


@dataclasses.dataclass(frozen=True)
class Segment:
    flv: Path
    xml: Path
    room: str
    title: str
    started_at: dt.datetime
    size: int
    mtime_ns: int
    flv_info: FlvInfo

    @property
    def duration_ms(self) -> int:
        return self.flv_info.duration_ms


def read_exact(stream: BinaryIO, size: int, label: str) -> bytes:
    data = stream.read(size)
    if len(data) != size:
        raise MergeError(f"truncated {label}")
    return data


def read_flv_header(stream: BinaryIO, path: Path) -> tuple[bytes, int]:
    header = read_exact(stream, 9, f"FLV header in {path}")
    if header[:3] != b"FLV" or header[3] != 1:
        raise MergeError(f"unsupported FLV header: {path}")
    data_offset = int.from_bytes(header[5:9], "big")
    if data_offset < 9 or data_offset > 1024 * 1024:
        raise MergeError(f"invalid FLV data offset in {path}: {data_offset}")
    rest = read_exact(stream, data_offset - 9 + 4, f"FLV preamble in {path}")
    if int.from_bytes(rest[-4:], "big") != 0:
        raise MergeError(f"invalid first previous-tag size in {path}")
    return header + rest, data_offset + 4


def tag_data_size(header: bytes) -> int:
    return int.from_bytes(header[1:4], "big")


def tag_timestamp(header: bytes) -> int:
    return int.from_bytes(header[4:7], "big") | (header[7] << 24)


def set_tag_timestamp(header: bytes, timestamp: int) -> bytes:
    if not 0 <= timestamp <= 0xFFFFFFFF:
        raise MergeError("merged FLV is too long for its 32-bit timestamp field")
    result = bytearray(header)
    result[4:7] = (timestamp & 0xFFFFFF).to_bytes(3, "big")
    result[7] = (timestamp >> 24) & 0xFF
    return bytes(result)


def scan_flv(path: Path) -> FlvInfo:
    max_timestamp = 0
    tags = 0
    script_bytes = 0
    with path.open("rb") as stream:
        _, header_size = read_flv_header(stream, path)
        while True:
            header = stream.read(11)
            if not header:
                break
            if len(header) != 11:
                raise MergeError(f"truncated FLV tag header in {path}")
            size = tag_data_size(header)
            timestamp = tag_timestamp(header)
            stream.seek(size, os.SEEK_CUR)
            previous_size = int.from_bytes(
                read_exact(stream, 4, f"FLV previous-tag size in {path}"), "big"
            )
            if previous_size != 11 + size:
                raise MergeError(
                    f"invalid FLV previous-tag size in {path} at tag {tags + 1}"
                )
            tags += 1
            max_timestamp = max(max_timestamp, timestamp)
            if header[0] == 18:
                script_bytes += 11 + size + 4
    if tags == 0:
        raise MergeError(f"FLV contains no tags: {path}")
    return FlvInfo(header_size, max_timestamp, tags, script_bytes)


def copy_bytes(source: BinaryIO, target: BinaryIO, size: int, label: str) -> None:
    remaining = size
    while remaining:
        block = source.read(min(COPY_BUFFER, remaining))
        if not block:
            raise MergeError(f"truncated {label}")
        target.write(block)
        remaining -= len(block)


def merge_flvs(segments: Sequence[Segment], output: Path) -> None:
    if not segments:
        raise MergeError("cannot merge an empty FLV list")

    with output.open("wb") as target:
        with segments[0].flv.open("rb") as first:
            preamble, _ = read_flv_header(first, segments[0].flv)
        target.write(preamble)

        offset_ms = 0
        for index, segment in enumerate(segments):
            with segment.flv.open("rb") as source:
                _, header_size = read_flv_header(source, segment.flv)
                if header_size != segment.flv_info.header_size:
                    raise MergeError(f"FLV changed while merging: {segment.flv}")
                tag_index = 0
                while True:
                    header = source.read(11)
                    if not header:
                        break
                    if len(header) != 11:
                        raise MergeError(f"truncated FLV tag header in {segment.flv}")
                    size = tag_data_size(header)
                    skip = index > 0 and header[0] == 18
                    if skip:
                        source.seek(size, os.SEEK_CUR)
                    else:
                        shifted = set_tag_timestamp(
                            header, tag_timestamp(header) + offset_ms
                        )
                        target.write(shifted)
                        copy_bytes(source, target, size, f"FLV tag in {segment.flv}")
                    previous = read_exact(
                        source, 4, f"FLV previous-tag size in {segment.flv}"
                    )
                    if int.from_bytes(previous, "big") != 11 + size:
                        raise MergeError(
                            f"invalid FLV tag {tag_index + 1} in {segment.flv}"
                        )
                    if not skip:
                        target.write(previous)
                    tag_index += 1
                if tag_index != segment.flv_info.tag_count:
                    raise MergeError(f"FLV changed while merging: {segment.flv}")
            offset_ms += segment.duration_ms + 1


def patch_first_metadata(path: Path, duration_seconds: float) -> None:
    """Patch common top-level AMF number fields without changing tag length."""
    with path.open("r+b") as stream:
        read_flv_header(stream, path)
        while True:
            header = stream.read(11)
            if not header:
                return
            size = tag_data_size(header)
            data_offset = stream.tell()
            if header[0] != 18:
                stream.seek(size + 4, os.SEEK_CUR)
                continue
            data = bytearray(read_exact(stream, size, f"metadata in {path}"))
            values = {
                b"\x00\x08duration\x00": float(duration_seconds),
                b"\x00\x08filesize\x00": float(path.stat().st_size),
            }
            changed = False
            for marker, value in values.items():
                position = data.find(marker)
                if position >= 0:
                    number_offset = position + len(marker)
                    if number_offset + 8 <= len(data):
                        data[number_offset : number_offset + 8] = struct.pack(
                            ">d", value
                        )
                        changed = True
            if changed:
                stream.seek(data_offset)
                stream.write(data)
            return


def xml_parser() -> ET.XMLParser:
    return ET.XMLParser(target=ET.TreeBuilder(insert_comments=True))


def parse_xml(path: Path) -> ET.ElementTree:
    try:
        return ET.parse(path, parser=xml_parser())
    except (ET.ParseError, OSError) as exc:
        raise MergeError(f"cannot parse XML {path}: {exc}") from exc


def shift_event(node: ET.Element, offset_seconds: float) -> float:
    if node.tag == "d":
        value = node.attrib.get("p", "")
        first, separator, rest = value.partition(",")
        if not separator:
            raise MergeError("danmaku element has an invalid p attribute")
        timestamp = float(first) + offset_seconds
        node.set("p", f"{timestamp:.3f},{rest}")
        return timestamp
    value = node.attrib.get("ts")
    if value is None:
        raise MergeError(f"{node.tag} element has no ts attribute")
    timestamp = float(value) + offset_seconds
    node.set("ts", f"{timestamp:.3f}")
    return timestamp


def merge_xmls(segments: Sequence[Segment], output: Path) -> int:
    if not segments:
        raise MergeError("cannot merge an empty XML list")
    first_tree = parse_xml(segments[0].xml)
    root = first_tree.getroot()
    for child in list(root):
        if isinstance(child.tag, str) and child.tag in EVENT_TAGS:
            root.remove(child)

    recorder = root.find("BililiveRecorder")
    if recorder is not None:
        recorder.set("merged", "by merge-bililive-fragments")

    offset_seconds = 0.0
    event_count = 0
    last_time = -1.0
    for segment in segments:
        source_root = parse_xml(segment.xml).getroot()
        for source_node in source_root:
            if not isinstance(source_node.tag, str) or source_node.tag not in EVENT_TAGS:
                continue
            node = copy.deepcopy(source_node)
            event_time = shift_event(node, offset_seconds)
            if event_time + 0.001 < last_time:
                raise MergeError(f"XML events are out of order in {segment.xml}")
            root.append(node)
            event_count += 1
            last_time = max(last_time, event_time)
        offset_seconds += (segment.duration_ms + 1) / 1000.0

    ET.indent(root, space="  ")
    body = ET.tostring(root, encoding="utf-8", short_empty_elements=True)
    with output.open("wb") as stream:
        stream.write(b'\xef\xbb\xbf<?xml version="1.0" encoding="utf-8"?>\n')
        stream.write(b'<?xml-stylesheet type="text/xsl" href="#s"?>\n')
        stream.write(body)
        stream.write(b"\n")
    return event_count


def parse_filename(path: Path) -> tuple[str, str, dt.datetime] | None:
    match = FILENAME_RE.match(path.name)
    if not match:
        return None
    stamp = dt.datetime.strptime(
        match.group("date") + match.group("time"), "%Y%m%d%H%M%S"
    ).replace(microsecond=int(match.group("millis")) * 1000)
    return match.group("room"), match.group("title"), stamp


def collect_segments(
    source: Path, settle_seconds: int
) -> tuple[list[Segment], list[tuple[str, dt.datetime, Path]]]:
    now = time.time()
    result: list[Segment] = []
    pending: list[tuple[str, dt.datetime, Path]] = []
    for flv in sorted(source.glob("*.flv")):
        parsed = parse_filename(flv)
        if parsed is None:
            print(f"WARN: ignored unrecognized FLV name: {flv.name}")
            continue
        room, title, started_at = parsed
        xml = flv.with_suffix(".xml")
        if not xml.is_file():
            print(f"WARN: ignored FLV without matching XML: {flv.name}")
            if now - flv.stat().st_mtime < settle_seconds:
                pending.append((room, started_at, flv))
            continue
        stat = flv.stat()
        if now - max(stat.st_mtime, xml.stat().st_mtime) < settle_seconds:
            print(f"INFO: ignored recently modified pair: {flv.name}")
            pending.append((room, started_at, flv))
            continue
        info = scan_flv(flv)
        parse_xml(xml)
        result.append(
            Segment(flv, xml, room, title, started_at, stat.st_size, stat.st_mtime_ns, info)
        )
    return sorted(result, key=lambda item: (item.room, item.started_at)), pending


def split_sessions(
    segments: Sequence[Segment], max_gap_seconds: float
) -> list[list[Segment]]:
    sessions: list[list[Segment]] = []
    for segment in segments:
        if not sessions:
            sessions.append([segment])
            continue
        previous = sessions[-1][-1]
        previous_end = previous.started_at + dt.timedelta(
            milliseconds=previous.duration_ms
        )
        gap = (segment.started_at - previous_end).total_seconds()
        if segment.room != previous.room or gap > max_gap_seconds:
            sessions.append([segment])
        else:
            sessions[-1].append(segment)
    return sessions


def session_has_pending_source(
    session: Sequence[Segment],
    pending: Sequence[tuple[str, dt.datetime, Path]],
    max_gap_seconds: float,
) -> Path | None:
    last = session[-1]
    last_end = last.started_at + dt.timedelta(milliseconds=last.duration_ms)
    for room, started_at, path in pending:
        if room != last.room or started_at < last.started_at:
            continue
        if (started_at - last_end).total_seconds() <= max_gap_seconds:
            return path
    return None


def estimated_size(segments: Sequence[Segment]) -> int:
    if not segments:
        return 0
    size = segments[0].size
    for segment in segments[1:]:
        size += (
            segment.size
            - segment.flv_info.header_size
            - segment.flv_info.script_tag_bytes
        )
    return size


def partition_session(
    segments: Sequence[Segment], minimum_bytes: int
) -> list[list[Segment]]:
    parts: list[list[Segment]] = []
    current: list[Segment] = []
    for segment in segments:
        current.append(segment)
        if estimated_size(current) >= minimum_bytes:
            parts.append(current)
            current = []
    if current:
        if parts:
            parts[-1].extend(current)
        else:
            parts.append(current)
    return parts


def safe_title(title: str) -> str:
    title = re.sub(r"[\\/:*?\"<>|\x00-\x1f]", "_", title).strip(" .")
    return title[:80] or "untitled"


def session_prefix(session: Sequence[Segment]) -> str:
    first = session[0]
    return f"merged-{first.room}-{first.started_at:%Y%m%d-%H%M%S}"


def signature(session: Sequence[Segment], minimum_bytes: int) -> dict:
    return {
        "minimum_bytes": minimum_bytes,
        "sources": [
            {
                "name": item.flv.name,
                "size": item.size,
                "mtime_ns": item.mtime_ns,
                "duration_ms": item.duration_ms,
            }
            for item in session
        ],
    }


def format_mb(size: int) -> str:
    return f"{size / 1_000_000:.1f} MB"


def existing_manifest_matches(path: Path, expected: dict) -> bool:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    outputs = data.get("outputs") or []
    return data.get("signature") == expected and all(
        (path.parent / item["flv"]).is_file()
        and (path.parent / item["xml"]).is_file()
        for item in outputs
    )


def make_temp_path(output_dir: Path, suffix: str) -> Path:
    handle, name = tempfile.mkstemp(prefix=".merge-", suffix=suffix, dir=output_dir)
    os.close(handle)
    path = Path(name)
    path.unlink()
    return path


def create_single_flv(source: Path, target: Path) -> None:
    try:
        os.link(source, target)
    except OSError:
        shutil.copy2(source, target)


def process_session(
    session: Sequence[Segment],
    output_dir: Path,
    minimum_bytes: int,
    allow_small_session: bool,
    force: bool,
    dry_run: bool,
) -> bool:
    prefix = session_prefix(session)
    manifest = output_dir / f"{prefix}.manifest.json"
    expected_signature = signature(session, minimum_bytes)
    parts = partition_session(session, minimum_bytes)
    total_size = estimated_size(session)

    print(
        f"\nSession {prefix}: {len(session)} source(s), {format_mb(total_size)}, "
        f"{len(parts)} output part(s)"
    )
    for index, part in enumerate(parts, 1):
        print(
            f"  part {index:03d}: {len(part)} source(s), "
            f"estimated {format_mb(estimated_size(part))}"
        )

    if total_size < minimum_bytes and not allow_small_session:
        print(
            f"SKIP: whole session is below {format_mb(minimum_bytes)}; "
            "use --allow-small-session to output it"
        )
        return True
    if dry_run:
        return True
    if existing_manifest_matches(manifest, expected_signature):
        print("SKIP: outputs already match these source files")
        return True

    existing = list(output_dir.glob(f"{prefix}-part*.flv")) + list(
        output_dir.glob(f"{prefix}-part*.xml")
    )
    if (manifest.exists() or existing) and not force:
        print(f"ERROR: existing outputs differ; rerun with --force: {prefix}")
        return False

    temporary: list[Path] = []
    completed: list[tuple[Path, Path, Path, Path, FlvInfo, int, list[str]]] = []
    try:
        for index, part in enumerate(parts, 1):
            title = safe_title(part[0].title)
            base = f"{prefix}-part{index:03d}-{title}"
            final_flv = output_dir / f"{base}.flv"
            final_xml = output_dir / f"{base}.xml"
            temp_flv = make_temp_path(output_dir, ".flv")
            temp_xml = make_temp_path(output_dir, ".xml")
            temporary.extend((temp_flv, temp_xml))

            print(f"BUILD: {final_flv.name}")
            if len(part) == 1:
                create_single_flv(part[0].flv, temp_flv)
                shutil.copy2(part[0].xml, temp_xml)
                events = sum(1 for node in parse_xml(temp_xml).getroot() if node.tag in EVENT_TAGS)
            else:
                merge_flvs(part, temp_flv)
                duration_ms = sum(item.duration_ms + 1 for item in part) - 1
                patch_first_metadata(temp_flv, duration_ms / 1000.0)
                events = merge_xmls(part, temp_xml)

            verified = scan_flv(temp_flv)
            if verified.duration_ms != sum(item.duration_ms + 1 for item in part) - 1:
                raise MergeError(f"duration verification failed for {final_flv.name}")
            if temp_flv.stat().st_size < minimum_bytes and total_size >= minimum_bytes:
                raise MergeError(f"output is below minimum size: {final_flv.name}")
            parse_xml(temp_xml)
            completed.append(
                (
                    temp_flv,
                    temp_xml,
                    final_flv,
                    final_xml,
                    verified,
                    events,
                    [item.flv.name for item in part],
                )
            )

        new_paths = set()
        outputs = []
        for temp_flv, temp_xml, final_flv, final_xml, info, events, sources in completed:
            os.replace(temp_flv, final_flv)
            os.replace(temp_xml, final_xml)
            new_paths.update((final_flv, final_xml))
            outputs.append(
                {
                    "flv": final_flv.name,
                    "xml": final_xml.name,
                    "size": final_flv.stat().st_size,
                    "duration_ms": info.duration_ms,
                    "events": events,
                    "sources": sources,
                }
            )
            print(
                f"DONE: {final_flv.name} ({format_mb(final_flv.stat().st_size)}, "
                f"{info.duration_ms / 1000:.1f}s, {events} XML event(s))"
            )

        if force:
            for old_path in existing:
                if old_path not in new_paths:
                    old_path.unlink(missing_ok=True)
        manifest_data = {
            "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            "signature": expected_signature,
            "outputs": outputs,
        }
        manifest_temp = make_temp_path(output_dir, ".json")
        temporary.append(manifest_temp)
        manifest_temp.write_text(
            json.dumps(manifest_data, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(manifest_temp, manifest)
        return True
    except (MergeError, OSError, ValueError) as exc:
        print(f"ERROR: {prefix}: {exc}", file=sys.stderr)
        return False
    finally:
        for path in temporary:
            path.unlink(missing_ok=True)


class DirectoryLock:
    def __init__(self, path: Path):
        self.path = path
        self.stream: BinaryIO | None = None

    def __enter__(self) -> "DirectoryLock":
        self.stream = self.path.open("a+b")
        try:
            import fcntl

            fcntl.flock(self.stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except ImportError:
            pass
        except BlockingIOError as exc:
            raise MergeError("another merge process is already running") from exc
        return self

    def __exit__(self, *_: object) -> None:
        if self.stream is not None:
            self.stream.close()


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Losslessly merge BililiveRecorder FLV/XML pairs into parts that are "
            "at least the requested size. Raw files are never modified or deleted."
        )
    )
    parser.add_argument("source", nargs="?", type=Path, default=DEFAULT_SOURCE)
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--min-size-mb", type=float, default=1000.0)
    parser.add_argument("--max-gap-minutes", type=float, default=30.0)
    parser.add_argument("--settle-seconds", type=int, default=300)
    parser.add_argument("--allow-small-session", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    source = args.source.expanduser().resolve()
    output_dir = (
        args.output_dir.expanduser().resolve()
        if args.output_dir
        else source / "merged"
    )
    minimum_bytes = int(args.min_size_mb * 1_000_000)
    if minimum_bytes <= 0:
        raise SystemExit("--min-size-mb must be greater than zero")
    if args.max_gap_minutes < 0 or args.settle_seconds < 0:
        raise SystemExit("gap and settle values cannot be negative")
    if not source.is_dir():
        raise SystemExit(f"source directory does not exist: {source}")

    output_dir.mkdir(parents=True, exist_ok=True)
    print(f"Source : {source}")
    print(f"Output : {output_dir}")
    print(f"Minimum: {format_mb(minimum_bytes)} (decimal MB)")
    try:
        with DirectoryLock(output_dir / ".merge.lock"):
            segments, pending = collect_segments(source, args.settle_seconds)
            if not segments:
                print("No complete FLV/XML pairs found.")
                return 0
            max_gap_seconds = args.max_gap_minutes * 60
            sessions = split_sessions(segments, max_gap_seconds)
            success = True
            for session in sessions:
                pending_path = session_has_pending_source(
                    session, pending, max_gap_seconds
                )
                if pending_path is not None:
                    print(
                        f"\nSKIP: session {session_prefix(session)} is still active "
                        f"({pending_path.name})"
                    )
                    continue
                success = (
                    process_session(
                        session,
                        output_dir,
                        minimum_bytes,
                        args.allow_small_session,
                        args.force,
                        args.dry_run,
                    )
                    and success
                )
            return 0 if success else 1
    except MergeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
