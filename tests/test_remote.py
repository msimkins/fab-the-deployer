from __future__ import annotations

import ast
import io
import os
import shlex
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from deploy.errors import DeployError
from deploy.remote import write_private_file, write_remote_file


class FakeConnection:
    def __init__(self) -> None:
        self.commands: list[str] = []
        self.sudo_command = ""
        self.uploaded_path = ""
        self.uploaded_content = ""

    def run(self, command: str, **kwargs: object) -> SimpleNamespace:
        self.commands.append(command)
        if command.startswith("test -d "):
            return SimpleNamespace(ok=True, failed=False, stdout="")
        if command.startswith("test -w "):
            return SimpleNamespace(ok=False, failed=True, stdout="")
        if command == "id -u":
            return SimpleNamespace(ok=True, failed=False, stdout="1001")
        if command == "mktemp":
            return SimpleNamespace(ok=True, failed=False, stdout="/tmp/fabdeploy-test")
        if command.startswith("rm -f -- "):
            return SimpleNamespace(ok=True, failed=False, stdout="")
        raise AssertionError(f"Unexpected remote command: {command}")

    def sudo(self, command: str, **kwargs: object) -> SimpleNamespace:
        self.sudo_command = command
        return SimpleNamespace(ok=True, failed=False, stdout="")

    def put(self, *args: object, **kwargs: object) -> None:
        stream = args[0]
        if not isinstance(stream, io.BytesIO):
            raise AssertionError("Expected a byte stream for the staged file.")
        self.uploaded_path = str(kwargs["remote"])
        self.uploaded_content = stream.getvalue().decode("utf-8")


def _context(connection: FakeConnection) -> SimpleNamespace:
    return SimpleNamespace(
        connection=connection,
        config=SimpleNamespace(get=lambda dotted, default=None: default),
    )


def test_sudo_file_write_rejects_symlinked_staging_source() -> None:
    connection = FakeConnection()

    write_remote_file(
        _context(connection),
        "sensitive configuration",
        "/etc/nginx/sites-available/example.conf",
        mode=0o600,
    )

    assert connection.uploaded_path == "/tmp/fabdeploy-test"
    assert connection.uploaded_content == "sensitive configuration"
    assert "os.O_NOFOLLOW" in connection.sudo_command
    assert "stat.S_ISREG" in connection.sudo_command
    assert "source_info.st_uid != int(owner)" in connection.sudo_command
    assert "source_info.st_nlink != 1" in connection.sudo_command
    assert "tempfile.mkstemp" in connection.sudo_command
    assert "os.fchmod(output_file.fileno(), int(mode, 8))" in connection.sudo_command
    assert "os.replace(staged, destination)" in connection.sudo_command
    assert "/etc/nginx/sites-available/example.conf" in connection.sudo_command
    assert all("install " not in command for command in connection.commands)
    assert connection.commands == [
        "test -d /etc/nginx/sites-available",
        "test -w /etc/nginx/sites-available",
        "id -u",
        "mktemp",
        "rm -f -- /tmp/fabdeploy-test",
    ]


def test_sudo_copy_script_rejects_symlink_and_replaces_destination_atomically(
    tmp_path: Path,
) -> None:
    connection = FakeConnection()
    write_remote_file(
        _context(connection),
        "staged content",
        "/etc/nginx/sites-available/example.conf",
        mode=0o600,
    )
    command_parts = shlex.split(connection.sudo_command)
    script = command_parts[2]
    ast.parse(script)

    secret = tmp_path / "secret"
    secret.write_text("protected contents", encoding="utf-8")
    staged_link = tmp_path / "staged-link"
    staged_link.symlink_to(secret)
    destination = tmp_path / "destination"
    rejected = subprocess.run(
        [sys.executable, "-c", script, str(staged_link), str(destination), "600", str(os.getuid())],
        capture_output=True,
        check=False,
        text=True,
    )
    assert rejected.returncode != 0
    assert secret.read_text(encoding="utf-8") == "protected contents"
    assert not destination.exists()

    staged = tmp_path / "staged"
    staged.write_text("safe content", encoding="utf-8")
    linked_target = tmp_path / "existing-target"
    linked_target.write_text("keep this file", encoding="utf-8")
    destination.symlink_to(linked_target)
    installed = subprocess.run(
        [sys.executable, "-c", script, str(staged), str(destination), "600", str(os.getuid())],
        capture_output=True,
        check=False,
        text=True,
    )
    assert installed.returncode == 0, installed.stderr
    assert destination.read_text(encoding="utf-8") == "safe content"
    assert destination.stat().st_mode & 0o777 == 0o600
    assert linked_target.read_text(encoding="utf-8") == "keep this file"


def test_sudo_file_write_can_be_disabled(tmp_path: Path) -> None:
    connection = FakeConnection()
    context = _context(connection)

    with pytest.raises(DeployError, match="sudo fallback is disabled"):
        write_remote_file(
            context,
            "content",
            "/etc/nginx/sites-available/example.conf",
            allow_sudo_fallback=False,
        )

    assert connection.sudo_command == ""


def test_write_private_file_uses_atomic_replace(tmp_path: Path) -> None:
    class Connection:
        def __init__(self) -> None:
            self.commands: list[str] = []
            self.stream = ""

        def run(self, command: str, **kwargs: object) -> SimpleNamespace:
            self.commands.append(command)
            if command.startswith("test -d "):
                return SimpleNamespace(ok=True, failed=False, stdout="")
            self.stream = kwargs["in_stream"].read()
            return SimpleNamespace(ok=True, failed=False, stdout="")

    connection = Connection()
    ctx = SimpleNamespace(
        connection=connection,
        config=SimpleNamespace(get=lambda key, default=None: default),
    )

    write_private_file(ctx, "SECRET=1\n", "/home/deploy/apps/example/shared/.env")

    command = connection.commands[-1]
    assert "os.replace(temp, destination)" in command
    assert "os.fchmod(fd, 0o600)" in command
    assert "os.O_NOFOLLOW" not in command
    assert "/home/deploy/apps/example/shared/.env" in command
    assert connection.stream == "SECRET=1\n"
