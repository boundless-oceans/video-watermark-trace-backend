from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from vwt_api import export_package


class ExportPackageTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.source = self.root / "source.mp4"
        self.payload = b"A" * (1024 * 1024) + b"B" * (1024 * 1024) + b"final chunk"
        self.source.write_bytes(self.payload)
        self.package = self.root / "media.vwtpkg"
        self.output = self.root / "output.mp4"
        self.password = b"sample only: test password"

    def pack(self):
        export_package.pack(self.source, self.package, self.password)

    def test_round_trip_preserves_bytes_and_randomizes_package(self):
        self.pack()
        other = self.root / "second.vwtpkg"
        export_package.pack(self.source, other, self.password)
        self.assertNotEqual(self.package.read_bytes(), other.read_bytes())
        export_package.verify(self.package, self.password)
        self.assertFalse(self.output.exists())
        export_package.unpack(self.package, self.output, self.password)
        self.assertEqual(self.output.read_bytes(), self.payload)
        self.assertEqual(self.source.read_bytes(), self.payload)

    def test_invalid_password_or_package_leaves_no_output(self):
        self.pack()
        original = self.package.read_bytes()
        length = export_package.HEADER.size
        record_size = export_package.CHUNK_BYTES + export_package.TAG_BYTES
        first = original[length:length + record_size]
        second = original[length + record_size:length + record_size * 2]
        damaged_tail = original[:-1] + bytes([original[-1] ^ 1])
        wrong_salt = original[:8] + bytes([original[8] ^ 1]) + original[9:]
        reordered = original[:length] + second + first + original[length + 2 * record_size:]
        for label, packet, password in (
            ("password", original, b"incorrect password"),
            ("header", wrong_salt, self.password),
            ("ciphertext", damaged_tail, self.password),
            ("truncated", original[:-1], self.password),
            ("extra bytes", original + b"!", self.password),
            ("reordered chunks", reordered, self.password),
        ):
            with self.subTest(label=label):
                self.package.write_bytes(packet)
                with self.assertRaises(export_package.PackageError):
                    export_package.unpack(self.package, self.output, password)
                self.assertFalse(self.output.exists())
                self.assertEqual(set(self.root.iterdir()), {self.source, self.package})

    def test_interrupted_publication_preserves_other_files_and_can_retry(self):
        with patch.object(export_package, "publish_new_file", side_effect=OSError("simulated failure")):
            with self.assertRaises(OSError):
                self.pack()
        self.assertEqual(set(self.root.iterdir()), {self.source})
        self.pack()
        with patch.object(export_package, "publish_new_file", side_effect=OSError("simulated failure")):
            with self.assertRaises(OSError):
                export_package.unpack(self.package, self.output, self.password)
        self.assertEqual(set(self.root.iterdir()), {self.source, self.package})
        export_package.unpack(self.package, self.output, self.password)
        with self.assertRaises(FileExistsError):
            export_package.unpack(self.package, self.output, self.password)
        self.assertEqual(self.output.read_bytes(), self.payload)
