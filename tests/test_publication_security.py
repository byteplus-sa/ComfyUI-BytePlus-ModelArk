import contextlib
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
    def test_publication_scan_is_independent_of_chunk_boundaries(self):
        fixtures = [
            (b"&quot;api_key&quot;: &quot;your-byteplus-api-key&quot;", False),
            (b"&quot;api_key&quot;: &quot;your-byteplus-api-key-alt&quot;", True),
            (b"https://example.invalid/?w=1&amp;Signature=" + b"0" * 32, True),
            (b"BYTEPLUS_CV_API_KEY=" + b"A" * 32, True),
        ]
        # Split each fixture across the read and overlap boundaries, including inside HTML entities.
        with patch.object(checker, "CHUNK_SIZE", checker.OVERLAP_SIZE + 100):
            for fixture, blocked in fixtures:
                for boundary in (100, checker.CHUNK_SIZE):
                    for split in range(len(fixture) + 1):
                        data = b" " * (boundary - split) + fixture + b" " * checker.OVERLAP_SIZE
                        with self.subTest(boundary=boundary, split=split, blocked=blocked):
                            if blocked:
                                with self.assertRaises(checker.PublicationError):
                                    checker.scan(io.BytesIO(data), "index.html")
                            else:
                                checker.scan(io.BytesIO(data), "index.html")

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
            self.assertFalse(Path(upload_file.call_args.args[1]).exists())

    @contextlib.contextmanager
    def _tested_package(self):
        with tempfile.TemporaryDirectory() as scratch:
            repo = Path(scratch)
            archive = repo / "node.zip"
            with zipfile.ZipFile(archive, "w") as package:
                package.writestr("module.py", b"tested")
            digest = checker.archive_sha256(archive)
            oid = checker.blob_id(io.BytesIO(b"tested"), 6, "sha1")
            with (
                patch.object(checker, "check_registry_source"),
                patch.object(checker, "registry_inventory", return_value={"module.py": ("100644", oid)}),
                patch.object(checker, "git", return_value=b"sha1\n"),
            ):
                yield repo, digest

    def test_only_the_inspected_digest_authorizes_publication(self):
        with self._tested_package() as (repo, digest):
            for approval in ("", digest[:-1], digest + "0", digest[1:] + digest[0]):
                with (
                    self.subTest(length=len(approval)),
                    patch.dict(checker.os.environ, REGISTRY_ACCESS_TOKEN="fixture", REGISTRY_ARCHIVE_SHA256=approval),
                    patch.object(checker, "registry_commands") as commands,
                    self.assertRaisesRegex(checker.PublicationError, "archive"),
                ):
                    checker.publish_registry_archive(repo, "tested")
                commands.assert_not_called()

    def test_cli_failures_never_expose_diagnostics_or_retry(self):
        marker = "private response details"
        with self._tested_package() as (repo, digest):
            for stage in range(3):
                for exception in (RuntimeError, SystemExit):
                    output = io.StringIO()

                    def fail(*_args, error=exception):
                        print(marker)
                        print(marker, file=checker.sys.stderr)
                        raise error(marker)

                    steps = [Mock(), Mock(return_value=SimpleNamespace(signedUrl="https://example.invalid/")), Mock()]
                    steps[stage].side_effect = fail
                    with (
                        self.subTest(stage=stage, exception=exception),
                        patch.dict(checker.os.environ, REGISTRY_ACCESS_TOKEN="fixture", REGISTRY_ARCHIVE_SHA256=digest),
                        patch.object(checker, "registry_commands", return_value=steps),
                        contextlib.redirect_stdout(output),
                        contextlib.redirect_stderr(output),
                    ):
                        with self.assertRaises(checker.PublicationError) as caught:
                            checker.publish_registry_archive(repo, "tested")
                        self.assertNotIn(marker, str(caught.exception) + output.getvalue())
                        self.assertEqual([step.call_count for step in steps], [int(i <= stage) for i in range(3)])

    def test_a_changed_private_archive_stops_before_the_next_network_call(self):
        with self._tested_package() as (repo, digest):
            for stage in ["validation", "version"]:

                def change_archive(*_args):
                    path = copy.call_args.args[1]
                    path.chmod(0o600)
                    path.write_bytes(b"changed")
                    return SimpleNamespace(signedUrl="https://example.invalid/")

                validate, publish, upload = Mock(), Mock(), Mock()
                target = validate if stage == "validation" else publish
                target.side_effect = change_archive
                with (
                    self.subTest(stage=stage),
                    patch.dict(checker.os.environ, REGISTRY_ACCESS_TOKEN="fixture", REGISTRY_ARCHIVE_SHA256=digest),
                    patch.object(checker, "copy_registry_archive", wraps=checker.copy_registry_archive) as copy,
                    patch.object(checker, "registry_commands", return_value=(validate, publish, upload)),
                    self.assertRaises(checker.PublicationError),
                ):
                    checker.publish_registry_archive(repo, "tested")
                self.assertEqual(publish.call_count, int(stage == "version"))
                upload.assert_not_called()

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
