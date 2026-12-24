# coding=utf-8
"""Access control, smbclient command safety, encryption flags and timeouts."""
import subprocess
import types

import pytest

import octoprint_nasbackup


class Forbidden(Exception):
    pass


@pytest.fixture
def fake_flask(monkeypatch):
    def abort(code):
        raise Forbidden(code)

    monkeypatch.setattr(octoprint_nasbackup, "flask", types.SimpleNamespace(
        abort=abort, jsonify=lambda data: data))


def allow(monkeypatch, allowed):
    monkeypatch.setattr(
        octoprint_nasbackup.Permissions.SETTINGS, "can", lambda: allowed)


def fake_samba(monkeypatch, version):
    def run(args, **kwargs):
        assert args == ["smbclient", "--version"]
        if version is None:
            raise FileNotFoundError()
        return types.SimpleNamespace(stdout=version, returncode=0)

    monkeypatch.setattr(subprocess, "run", run)


def test_nas_login_is_admin_only(plugin):
    restricted = plugin.get_settings_restricted_paths()["admin"]
    for key in ("smb_username", "smb_password", "smb_domain"):
        assert [key] in restricted
        assert key in plugin.get_settings_defaults()


def test_api_requires_login(plugin):
    assert plugin.is_api_protected() is True


@pytest.mark.parametrize("command", ["trigger_backup", "test_connection", "clear_logs"])
def test_api_commands_need_settings_permission(plugin, fake_flask, monkeypatch, command):
    allow(monkeypatch, False)
    plugin._run_backup = plugin._test_connection = lambda **kw: pytest.fail("command ran")
    plugin._log_entries.append("keep me")
    with pytest.raises(Forbidden, match="403"):
        plugin.on_api_command(command, {})
    assert list(plugin._log_entries) == ["keep me"]


def test_api_get_needs_settings_permission(plugin, fake_flask, monkeypatch):
    allow(monkeypatch, False)
    with pytest.raises(Forbidden, match="403"):
        plugin.on_api_get(None)


def test_api_works_with_settings_permission(plugin, fake_flask, monkeypatch):
    allow(monkeypatch, True)
    plugin._log_entries.append("line")
    assert plugin.on_api_get(None)["logs"] == ["line"]
    assert plugin.on_api_command("clear_logs", {}) == {"success": True}
    assert not plugin._log_entries


@pytest.mark.parametrize("subdir", ['a"b', "a;b", 'x"; deltree "y', "a\nb", "a\x7fb"])
def test_unsafe_subdir_never_reaches_smbclient(plugin, monkeypatch, subdir):
    plugin._settings.values["smb_subdir"] = subdir
    plugin._smb_exec = lambda *a, **kw: pytest.fail("smbclient called")
    monkeypatch.setattr(octoprint_nasbackup.shutil, "which", lambda name: name)
    with pytest.raises(RuntimeError, match="sub-directory"):
        plugin._transfer_smbclient("b.zip", "host", "2026-11-15_120000")
    with pytest.raises(RuntimeError, match="sub-directory"):
        plugin._apply_retention("host", "smbclient")
    result = plugin._test_connection()
    assert result["success"] is False and "sub-directory" in result["message"]


@pytest.mark.parametrize("subdir", ["OctoPrint", "Backups/3D Drucker/Ümläut", "a\\b", "it's"])
def test_normal_subdir_is_kept(plugin, subdir):
    plugin._settings.values["smb_subdir"] = subdir
    assert plugin._get_smb_subdir() == subdir


def test_no_encryption_flags_by_default(plugin):
    args = plugin._smb_args("creds", "ls")
    assert "-e" not in args and not [a for a in args if "encrypt" in a]


@pytest.mark.parametrize("version,flag", [
    ("Version 4.13.13-Debian", "-e"),
    ("Version 4.15.0", "--option=client smb encrypt=required"),
    ("Version 4.17.12-Debian", "--option=client smb encrypt=required"),
    ("garbage", "--option=client smb encrypt=required"),
    (None, "--option=client smb encrypt=required"),
])
def test_encryption_flag_matches_samba_version(plugin, monkeypatch, version, flag):
    plugin._settings.values["smb_encrypt"] = True
    fake_samba(monkeypatch, version)
    args = plugin._smb_args("creds", "ls")
    assert flag in args
    assert args[-2:] == ["-c", "ls"]


def test_transfer_timeout_grows_with_size(plugin):
    assert plugin._transfer_timeout(1) == 600
    assert plugin._transfer_timeout(1024 ** 3) == 4096


def test_zip_upload_uses_transfer_timeout(plugin, tmp_path, monkeypatch):
    path = tmp_path / "b.zip"
    path.write_bytes(b"x")
    calls = []

    def fake_exec(command, timeout=120):
        calls.append((command, timeout))
        return 0, "", ""

    plugin._smb_exec = fake_exec
    plugin._verify_remote_zip = lambda *a: None
    monkeypatch.setattr(plugin, "_transfer_timeout", lambda size: 1234)
    plugin._transfer_smbclient(str(path), "host", "2026-11-15_120000")
    assert [t for c, t in calls if c.startswith('put "{}"'.format(path))] == [1234]
