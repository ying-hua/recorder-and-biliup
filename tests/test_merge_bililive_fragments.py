import datetime as dt
import struct
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

import merge_bililive_fragments as merger


def flv_tag(kind: int, timestamp: int, data: bytes) -> bytes:
    header = bytearray(11)
    header[0] = kind
    header[1:4] = len(data).to_bytes(3, "big")
    header[4:7] = (timestamp & 0xFFFFFF).to_bytes(3, "big")
    header[7] = timestamp >> 24
    return bytes(header) + data + (11 + len(data)).to_bytes(4, "big")


def metadata() -> bytes:
    data = (
        b"\x02\x00\x0aonMetaData\x08\x00\x00\x00\x02"
        b"\x00\x08duration\x00"
        + struct.pack(">d", 0.0)
        + b"\x00\x08filesize\x00"
        + struct.pack(">d", 0.0)
        + b"\x00\x00\x09"
    )
    return flv_tag(18, 0, data)


def write_flv(path: Path, timestamps: list[int]) -> merger.FlvInfo:
    content = b"FLV\x01\x05\x00\x00\x00\x09\x00\x00\x00\x00" + metadata()
    for timestamp in timestamps:
        content += flv_tag(9, timestamp, b"video")
        content += flv_tag(8, timestamp, b"audio")
    path.write_bytes(content)
    return merger.scan_flv(path)


def write_xml(path: Path, values: list[tuple[str, float]]) -> None:
    root = ET.Element("i")
    ET.SubElement(root, "BililiveRecorder", version="test")
    ET.SubElement(
        root,
        "BililiveRecorderRecordInfo",
        roomid="1",
        name="test",
        title="title",
        start_time="2026-01-01T00:00:00+00:00",
    )
    for kind, timestamp in values:
        if kind == "d":
            node = ET.SubElement(root, "d", p=f"{timestamp:.3f},1,25,16777215,0,0,0,0")
        else:
            node = ET.SubElement(root, kind, ts=f"{timestamp:.3f}")
        node.text = kind
    ET.ElementTree(root).write(path, encoding="utf-8", xml_declaration=True)


def segment(root: Path, index: int, timestamps: list[int], events):
    stamp = dt.datetime(2026, 1, 1, 0, 0, index)
    flv = root / f"录制-1-20260101-00000{index}-000-title.flv"
    xml = flv.with_suffix(".xml")
    info = write_flv(flv, timestamps)
    write_xml(xml, events)
    stat = flv.stat()
    return merger.Segment(flv, xml, "1", "title", stamp, stat.st_size, stat.st_mtime_ns, info)


class MergeTests(unittest.TestCase):
    def test_flv_and_xml_timestamps_are_shifted(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = segment(root, 0, [0, 1000], [("d", 0.5), ("sc", 0.8)])
            second = segment(root, 1, [0, 500], [("gift", 0.1), ("guard", 0.2)])
            output_flv = root / "merged.flv"
            output_xml = root / "merged.xml"

            merger.merge_flvs([first, second], output_flv)
            count = merger.merge_xmls([first, second], output_xml)
            info = merger.scan_flv(output_flv)

            self.assertEqual(info.duration_ms, 1501)
            self.assertEqual(info.tag_count, first.flv_info.tag_count + second.flv_info.tag_count - 1)
            self.assertEqual(count, 4)
            output_root = ET.parse(output_xml).getroot()
            self.assertEqual(output_root.findall("gift")[0].attrib["ts"], "1.101")
            self.assertEqual(output_root.findall("guard")[0].attrib["ts"], "1.201")

    def test_small_tail_is_folded_into_previous_part(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            items = [segment(root, i, [0, 100], []) for i in range(3)]
            threshold = merger.estimated_size(items[:2])
            parts = merger.partition_session(items, threshold)
            self.assertEqual([len(part) for part in parts], [3])

    def test_session_below_minimum_is_output_by_default(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "merged"
            output.mkdir()
            items = [segment(root, i, [0, 100], []) for i in range(2)]
            threshold = merger.estimated_size(items) + 1

            result = merger.process_session(
                items,
                output,
                threshold,
                False,
                False,
            )

            self.assertTrue(result)
            self.assertEqual(len(list(output.glob("*.flv"))), 1)
            self.assertEqual(len(list(output.glob("*.xml"))), 1)
            self.assertEqual(len(list(output.glob("*.manifest.json"))), 1)

    def test_allow_small_session_argument_is_removed(self):
        with self.assertRaises(SystemExit):
            merger.parse_args(["--allow-small-session"])

    def test_recent_fragment_blocks_the_connected_session(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            item = segment(root, 0, [0, 1000], [])
            pending_start = item.started_at + dt.timedelta(seconds=2)
            pending = [(item.room, pending_start, root / "active.flv")]
            self.assertEqual(
                merger.session_has_pending_source([item], pending, 1800),
                root / "active.flv",
            )


if __name__ == "__main__":
    unittest.main()
