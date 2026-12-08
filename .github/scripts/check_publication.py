"""Check the package and static site that CI sends to publishers."""

import argparse
import contextlib
import hashlib
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[2]
PUBLIC_PATH = "docs-site/public"
DIST_PATH = "docs-site/dist"
REGISTRY_ARCHIVE = "node.zip"
CHUNK_SIZE = 1024 * 1024
OVERLAP_SIZE = 2048
REQUIRED_PACKAGE_FILES = {"__init__.py", "pyproject.toml", "requirements.txt"}
BLOCKED_FILES = {"api_keys.json", "speech_api_keys.json", "mediakit_api_keys.json", "files_upload_cache.json"}
PLACEHOLDERS = {
    b"your_api_key_here",
    b"your-byteplus-api-key",
    b"your-iam-access-key",
    b"your-iam-secret-key",
    b"your-mediakit-key",
    b"your-modelark-api-key",
    b"your-modelark-key",
    b"your-seed-speech-key",
    b"your-vision-ai-key",
    b"replace-with-your-key",
}
RULES = {
    "private key": rb"-----BEGIN (?:RSA |EC |DSA |OPENSSH |ENCRYPTED |PGP )?PRIVATE KEY(?: BLOCK)?-----",
    "provider token": (
        rb"\b(?:gh[pousr]_[A-Za-z0-9]{28,255}|github_pat_[A-Za-z0-9_]{40,255}|"
        rb"AKIA[A-Z0-9]{16}|ASIA[A-Z0-9]{16}|(?:AKLT|AKTP)[A-Za-z0-9]{18,100}|"
        rb"xox[baprs]-[A-Za-z0-9-]{20,150}|sk-[A-Za-z0-9_-]{20,255}|AIza[0-9A-Za-z_-]{35})\b"
    ),
    "signed URL": (
        rb"(?i)(?:[?&]|&amp;|&#(?:x26|38);|\\u0026)"
        rb"(?:x-(?:tos|amz|goog|vod)-signature|signature|sig)=[A-Za-z0-9%_+/=-]{16,255}"
    ),
    "connection password": rb"(?i)\b(?:https?|postgres(?:ql)?|mysql|rediss?|mongodb(?:\+srv)?)://"
    rb"[^\s:/@]{1,100}:[^\s/@<>\"']{4,255}@",
    "credential assignment": (
        rb"(?i)\b(?:BYTEPLUS_(?:(?:SEED_SPEECH|VOD_MEDIAKIT|LAS|CV)_)?API_KEY|"
        rb"BYTEPLUS_(?:ACCESS_KEY|SECRET_KEY|SESSION_TOKEN)|ARK_API_KEY|"
        rb"SEED_SPEECH_API_KEY|REGISTRY_ACCESS_TOKEN)"
        rb"[\"']?\s{0,32}[:=]\s{0,32}[\"']?([A-Za-z0-9+/_.=-]{16,255})\b"
    ),
    "credential literal": (
        rb"(?i)\b(?:api[_-]?key|secret[_-]?key|access[_-]?token|client[_-]?secret|password)"
        rb"[\"']?\s{0,32}[:=]\s{0,32}[\"']([A-Za-z0-9+/_.=-]{20,255})[\"']"
    ),
    "API key header": rb"(?i)\bX-Api-Key[\"']?\s{0,32}[:=]\s{0,32}[\"']?([A-Za-z0-9._~+/=-]{16,255})\b",
    "bearer token": rb"(?i)\bBearer[ \t]{1,8}([A-Za-z0-9._~+/=-]{24,255})\b",
    "JWT": rb"\beyJ[A-Za-z0-9_-]{8,512}\.[A-Za-z0-9_-]{8,512}\.[A-Za-z0-9_-]{12,512}\b",
}
RULES = {kind: re.compile(pattern) for kind, pattern in RULES.items()}


class PublicationError(Exception):
    """The publication inputs did not meet a required invariant."""


def git(repo, *args):
    result = subprocess.run(["git", *args], cwd=repo, capture_output=True, check=False)
    if result.returncode:
        raise PublicationError(f"Git could not verify the publication inputs ({args[0]}).")
    return result.stdout


def require_revision(repo, revision):
    actual = git(repo, "rev-parse", "HEAD").strip().decode("ascii")
    if actual != revision:
        raise PublicationError("The checkout is at a different commit from the publication revision.")


def tree_files(repo, revision, prefix=None):
    args = ("ls-tree", "-rz", "--full-tree", revision)
    if prefix:
        args += ("--", prefix)
    files = {}
    for entry in git(repo, *args).split(b"\0"):
        if entry:
            metadata, path = entry.split(b"\t", 1)
            mode, _, oid = metadata.decode("ascii").split()
            files[os.fsdecode(path)] = (mode, oid)
    return files


def blocked_name(name):
    for part in PurePosixPath(name).parts:
        part = part.casefold()
        if part in {".env", ".git", ".artifacts"} or part.startswith(".env.") or part in BLOCKED_FILES:
            return True
    return False


def decode_quotes(data):
    return data.replace(b"&quot;", b'"').replace(b"&#39;", b"'").replace(b"&#x27;", b"'")


def found_credential(data, *, trailing_bytes=0):
    limit = len(decode_quotes(data[:-trailing_bytes])) if trailing_bytes else len(data)
    data = decode_quotes(data)
    for kind, pattern in RULES.items():
        for match in pattern.finditer(data):
            if match.start() >= limit:
                break
            if not pattern.groups or match[1].lower() not in PLACEHOLDERS:
                return kind
    return None


def label(name):
    if found_credential(os.fsencode(name)):
        return "<redacted filename>"
    return repr(name)


def scan(stream, name):
    carry = b""
    while chunk := stream.read(CHUNK_SIZE):
        data = carry + chunk
        kind = found_credential(data, trailing_bytes=OVERLAP_SIZE)
        if kind:
            raise PublicationError(f"Possible {kind} in {label(name)}. Inspect the file privately.")
        carry = data[-OVERLAP_SIZE:]
    if kind := found_credential(carry):
        raise PublicationError(f"Possible {kind} in {label(name)}. Inspect the file privately.")


def require_no_credential_filename(name):
    if blocked_name(name) or found_credential(os.fsencode(name)):
        raise PublicationError("The publication contains a credential filename. Inspect the file list privately.")


def blob_id(stream, size, algorithm):
    digest = hashlib.new(algorithm, usedforsecurity=False)
    digest.update(f"blob {size}\0".encode("ascii"))
    while chunk := stream.read(CHUNK_SIZE):
        digest.update(chunk)
    return digest.hexdigest()


def file_blob_id(path, algorithm):
    with path.open("rb") as stream:
        return blob_id(stream, os.fstat(stream.fileno()).st_size, algorithm)


def local_files(root):
    if root.is_symlink() or not root.is_dir():
        raise PublicationError("A required publication directory is missing or is a symbolic link.")

    def fail_walk(_error):
        raise PublicationError("A publication directory could not be enumerated.")

    files = {}
    for directory, dirs, names in os.walk(root, onerror=fail_walk):
        for item in dirs + names:
            path = Path(directory, item)
            name = path.relative_to(root).as_posix()
            require_no_credential_filename(name)
            mode = path.lstat().st_mode
            if stat.S_ISREG(mode):
                files[name] = path
            elif not stat.S_ISDIR(mode):
                raise PublicationError(f"Unsupported publication file type at {label(name)}.")
    return files


def check_registry_source(repo, revision, *, archive_expected=False):
    require_revision(repo, revision)
    git(repo, "diff", "--no-ext-diff", "--cached", "--quiet", revision, "--")
    git(repo, "diff", "--no-ext-diff", "--quiet", "--")
    untracked = {path for path in git(repo, "ls-files", "-z", "--others").split(b"\0") if path}
    allowed = {os.fsencode(REGISTRY_ARCHIVE)} if archive_expected else set()
    if untracked != allowed:
        raise PublicationError("Registry publication requires a clean checkout with only the expected package archive.")
    if not git(repo, "ls-files", "-z", "--cached"):
        raise PublicationError("Registry packaging requires Git to enumerate tracked files.")


def registry_inventory(repo, revision):
    require_revision(repo, revision)
    excluded = {
        os.fsdecode(path)
        for path in git(repo, "ls-files", "-z", "--cached", "--ignored", "--exclude-from=.comfyignore").split(b"\0")
        if path
    }
    expected = {name: entry for name, entry in tree_files(repo, revision).items() if name not in excluded}
    if not REQUIRED_PACKAGE_FILES.issubset(expected):
        raise PublicationError("The package filter removed a required runtime file.")
    return expected


def check_registry_archive(repo, revision, archive=None):
    expected = registry_inventory(repo, revision)
    algorithm = git(repo, "rev-parse", "--show-object-format").strip().decode("ascii")
    seen = set()
    with zipfile.ZipFile(archive if archive is not None else repo / REGISTRY_ARCHIVE) as package:
        for member in package.infolist():
            name = member.filename
            require_no_credential_filename(name)
            mode = stat.S_IFMT(member.external_attr >> 16)
            if (
                name != member.orig_filename
                or name in seen
                or name not in expected
                or expected[name][0] not in {"100644", "100755"}
                or mode not in {0, stat.S_IFREG}
                or member.is_dir()
            ):
                raise PublicationError(f"Unexpected Registry archive member at {label(name)}.")
            seen.add(name)
            with package.open(member) as stream:
                if blob_id(stream, member.file_size, algorithm) != expected[name][1]:
                    raise PublicationError(f"Registry archive member differs from the tested commit at {label(name)}.")
            with package.open(member) as stream:
                scan(stream, name)
    if seen != expected.keys():
        raise PublicationError("The Registry archive omits tracked package files.")


def archive_sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(CHUNK_SIZE):
            digest.update(chunk)
    return digest.hexdigest()


def copy_registry_archive(source, target):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(source, flags), "rb") as archive:
        metadata = os.fstat(archive.fileno())
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
            raise PublicationError("The Registry archive must be a regular file with one link.")
        with target.open("xb") as output:
            shutil.copyfileobj(archive, output, CHUNK_SIZE)
    target.chmod(stat.S_IRUSR)


def registry_commands():
    # These APIs are supplied by the CLI version pinned in .github/publish/requirements.txt.
    from comfy_cli.command.custom_nodes.command import (
        registry_api,
        upload_file_to_signed_url,
        validate_node_for_publishing,
    )

    return validate_node_for_publishing, registry_api.publish_node_version, upload_file_to_signed_url


def publish_registry_archive(repo, revision):
    token = os.environ.pop("REGISTRY_ACCESS_TOKEN", None)
    check_registry_source(repo, revision, archive_expected=True)
    if not token:
        raise PublicationError("The Registry publishing token is missing.")
    expected_digest = os.environ.get("REGISTRY_ARCHIVE_SHA256", "")
    if not re.fullmatch("[0-9a-f]{64}", expected_digest):
        raise PublicationError("The inspected Registry archive digest is missing or invalid.")
    with tempfile.TemporaryDirectory(prefix="byteplus-registry-") as scratch:
        # The uploader opens a filename. Give it a private copy so it cannot reopen the workspace file.
        archive = Path(scratch) / REGISTRY_ARCHIVE
        copy_registry_archive(repo / REGISTRY_ARCHIVE, archive)
        if archive_sha256(archive) != expected_digest:
            raise PublicationError("The Registry archive differs from the inspected archive.")
        check_registry_archive(repo, revision, archive)
        try:
            with (
                open(os.devnull, "w") as sink,
                contextlib.redirect_stdout(sink),
                contextlib.redirect_stderr(sink),
            ):
                validate, publish, upload = registry_commands()
                config = validate()
        except (Exception, SystemExit):
            raise PublicationError("The pinned Registry CLI could not validate the publishing configuration.") from None
        check_registry_source(repo, revision, archive_expected=True)
        if archive_sha256(archive) != expected_digest:
            raise PublicationError("The Registry archive changed before the version request.")
        try:
            response = publish(config, token)
        except Exception:
            raise PublicationError(
                "Registry could not initialize the release. Check the version status before retrying."
            ) from None
        check_registry_archive(repo, revision, archive)
        if archive_sha256(archive) != expected_digest:
            raise PublicationError(
                "The Registry archive changed before upload. Check the version status before retrying."
            )
        try:
            upload(response.signedUrl, os.fspath(archive))
        except Exception:
            raise PublicationError(
                "Registry archive upload failed. Check the version status before retrying."
            ) from None


def check_docs_source(repo, revision):
    require_revision(repo, revision)
    public_dir = repo / PUBLIC_PATH
    if public_dir.parent.is_symlink():
        raise PublicationError("The docs source directory is a symbolic link.")
    prefix = PUBLIC_PATH + "/"
    expected = {
        name.removeprefix(prefix): entry
        for name, entry in tree_files(repo, revision, PUBLIC_PATH).items()
        if name.startswith(prefix)
    }
    actual = local_files(public_dir)
    if not expected or actual.keys() != expected.keys():
        raise PublicationError("The docs public directory contains untracked or missing files.")
    algorithm = git(repo, "rev-parse", "--show-object-format").strip().decode("ascii")
    for name, path in actual.items():
        mode, oid = expected[name]
        if mode not in {"100644", "100755"} or file_blob_id(path, algorithm) != oid:
            raise PublicationError(f"Docs public source differs from the checkout commit at {label(name)}.")
    return expected, algorithm


def check_docs_artifact(repo, revision):
    expected, algorithm = check_docs_source(repo, revision)
    output = local_files(repo / DIST_PATH)
    if "index.html" not in output:
        raise PublicationError("The docs build output is missing its index page.")
    for name, (_, oid) in expected.items():
        if name not in output or file_blob_id(output[name], algorithm) != oid:
            raise PublicationError(f"Docs output is missing or changed at {label(name)}.")
    for name, path in output.items():
        with path.open("rb") as stream:
            scan(stream, name)


def main():
    checks = {
        "registry-source": check_registry_source,
        "registry-archive": check_registry_archive,
        "registry-publish": publish_registry_archive,
        "docs-source": check_docs_source,
        "docs-artifact": check_docs_artifact,
    }
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("check", choices=checks)
    parser.add_argument("revision")
    args = parser.parse_args()
    try:
        if args.check == "registry-publish" and Path.cwd().resolve() != ROOT:
            raise PublicationError("Start Registry publication from the repository root.")
        checks[args.check](ROOT, args.revision)
    except PublicationError as error:
        print(error, file=sys.stderr)
        return 1
    except (OSError, RuntimeError, ValueError, zipfile.BadZipFile) as error:
        print(f"Publication input could not be checked ({type(error).__name__}).", file=sys.stderr)
        return 1
    print("Publication input checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
