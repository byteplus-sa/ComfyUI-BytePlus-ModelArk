import importlib.util
import io
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

CHECKER_PATH = Path(__file__).resolve().parents[1] / ".github" / "scripts" / "check_publication.py"
SPEC = importlib.util.spec_from_file_location("check_publication", CHECKER_PATH)
checker = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(checker)


class PublicationSecurityTests(unittest.TestCase):
    def test_signed_url_check_crosses_chunk_boundary_without_echoing_value(self):
        signature = b"0123456789abcdefABCDEF0123456789"
        prefix = b"https://example.com/media?reference=sample&amp;X-Tos-Signature="
        data = b"x" * (checker.CHUNK_SIZE - len(prefix) // 2) + prefix + signature

        with self.assertRaisesRegex(checker.PublicationError, "signed URL") as error:
            checker.scan(io.BytesIO(data), "media.json")

        self.assertNotIn(signature.decode(), str(error.exception))

    def test_exact_placeholder_passes_but_similar_credential_is_blocked(self):
        template = b'{"api_key": "' + b"your-byteplus-api-key"
        checker.scan(io.BytesIO(template + b'"}'), "sample.json")
        with self.assertRaisesRegex(checker.PublicationError, "credential literal"):
            checker.scan(io.BytesIO(template + b'-different"}'), "sample.json")

    def test_an_untracked_public_file_blocks_docs_build(self):
        with tempfile.TemporaryDirectory() as scratch:
            repo = Path(scratch)
            public = repo / checker.PUBLIC_PATH
            public.mkdir(parents=True)
            (public / "tracked.json").write_bytes(b"{}")
            (public / "scratch.json").write_bytes(b"{}")
            tracked = {f"{checker.PUBLIC_PATH}/tracked.json": ("100644", "")}
            with (
                patch.object(checker, "require_revision"),
                patch.object(checker, "tree_files", return_value=tracked),
                self.assertRaisesRegex(checker.PublicationError, "untracked or missing files"),
            ):
                checker.check_docs_source(repo, "tested")

    def test_archive_rejects_changed_tested_content(self):
        expected = checker.blob_id(io.BytesIO(b"original"), len(b"original"), "sha1")
        with tempfile.TemporaryDirectory() as scratch:
            repo = Path(scratch)
            with zipfile.ZipFile(repo / "node.zip", "w") as archive:
                archive.writestr("module.py", b"changed")
            with (
                patch.object(checker, "registry_inventory", return_value={"module.py": ("100644", expected)}),
                patch.object(checker, "git", return_value=b"sha1\n"),
                self.assertRaisesRegex(checker.PublicationError, "differs from the tested commit"),
            ):
                checker.check_registry_archive(repo, "tested")

    def test_publish_uploads_exact_inspected_archive_from_private_copy(self):
        config = object()
        token = "test-publisher-token"
        content = b"original"
        oid = checker.blob_id(io.BytesIO(content), len(content), "sha1")
        expected = {"module.py": ("100644", oid)}
        with tempfile.TemporaryDirectory() as scratch:
            repo = Path(scratch)
            archive = repo / "node.zip"
            with zipfile.ZipFile(archive, "w") as package:
                package.writestr("module.py", content)
            inspected = archive.read_bytes()
            approval = {"REGISTRY_ACCESS_TOKEN": token, "REGISTRY_ARCHIVE_SHA256": checker.archive_sha256(archive)}

            def publish(_config, _token):
                archive.write_bytes(b"unrelated workspace bytes")
                return SimpleNamespace(signedUrl="https://example.invalid/fixture")

            def upload(url, path):
                self.assertEqual(url, "https://example.invalid/fixture")
                self.assertFalse(Path(path).is_relative_to(repo))
                self.assertEqual(Path(path).read_bytes(), inspected)

            def validate():
                self.assertNotIn("REGISTRY_ACCESS_TOKEN", checker.os.environ)
                return config

            validate_config = Mock(side_effect=validate)
            publish_version = Mock(side_effect=publish)
            upload_file = Mock(side_effect=upload)
            with (
                patch.dict(checker.os.environ, approval),
                patch.object(checker, "check_registry_source") as check_source,
                patch.object(checker, "registry_inventory", return_value=expected),
                patch.object(checker, "git", return_value=b"sha1\n"),
                patch.object(
                    checker, "registry_commands", return_value=(validate_config, publish_version, upload_file)
                ),
            ):
                checker.publish_registry_archive(repo, "tested")

            check_source.assert_called_with(repo, "tested", archive_expected=True)
            validate_config.assert_called_once_with()
            publish_version.assert_called_once_with(config, token)
            upload_file.assert_called_once()

    def test_publish_stops_before_registry_on_unverified_archive(self):
        with tempfile.TemporaryDirectory() as scratch:
            repo = Path(scratch)
            archive = repo / "node.zip"
            with zipfile.ZipFile(archive, "w") as package:
                package.writestr("module.py", b"wrong content")
            expected = {"module.py": ("100644", checker.blob_id(io.BytesIO(b"tested"), 6, "sha1"))}
            approval = {
                "REGISTRY_ACCESS_TOKEN": "test-publisher-token",
                "REGISTRY_ARCHIVE_SHA256": checker.archive_sha256(archive),
            }
            with (
                patch.dict(checker.os.environ, approval),
                patch.object(checker, "check_registry_source"),
                patch.object(checker, "registry_inventory", return_value=expected),
                patch.object(checker, "git", return_value=b"sha1\n"),
                patch.object(checker, "registry_commands") as commands,
                self.assertRaisesRegex(checker.PublicationError, "differs from the tested commit"),
            ):
                checker.publish_registry_archive(repo, "tested")
            commands.assert_not_called()


if __name__ == "__main__":
    unittest.main()
