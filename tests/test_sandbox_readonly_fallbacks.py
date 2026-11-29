# SPDX-License-Identifier: GPL-3.0-or-later

"""Unit tests for v1.5.5 read-only filesystem (Errno 30 / EROFS) protections and Flatpak self-overrides."""

import errno
import shutil
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from gnome_theme_manager.core.gtk4_linker import GTK4ThemeLinker
from gnome_theme_manager.core.installer import ThemeInstaller
from gnome_theme_manager.core.models import ThemeType
from gnome_theme_manager.core.sandbox_bridge import (
    APP_FLATPAK_ID,
    SELF_FLATPAK_WRITABLE_FILESYSTEMS,
    SandboxBridge,
    _is_safe_host_path,
    ensure_self_flatpak_writable_override,
    host_copy_directory,
    host_copy_file,
    host_remove_path,
    host_symlink,
    is_readonly_os_error,
)
from gnome_theme_manager.core.shell_editor import ShellThemeForkManager
from gnome_theme_manager.core.theme_forks import ThemeForkManager


def test_is_readonly_os_error_variants() -> None:
    """Verify detection of EROFS, EACCES, EPERM, and PermissionError."""
    assert is_readonly_os_error(OSError(errno.EROFS, "Read-only file system")) is True
    assert is_readonly_os_error(OSError(errno.EACCES, "Permission denied")) is True
    assert is_readonly_os_error(OSError(errno.EPERM, "Operation not permitted")) is True
    assert is_readonly_os_error(PermissionError("Blocked")) is True
    assert (
        is_readonly_os_error(
            shutil.Error([("src", "dst", "[Errno 30] Read-only file system: 'dst'")])
        )
        is True
    )
    assert is_readonly_os_error(OSError(errno.ENOENT, "No such file")) is False
    assert is_readonly_os_error(ValueError("bad")) is False


def test_host_bridge_primitives_with_mocked_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify host_copy_directory, host_remove_path, host_symlink, and host_copy_file invoke flatpak-spawn."""
    src_dir = tmp_path / "src_theme"
    src_dir.mkdir(parents=True)
    src_file = src_dir / "gtk.css"
    src_file.write_text("/* css */", encoding="utf-8")
    dst_dir = tmp_path / "dst_theme"
    dst_file = tmp_path / "gtk-4.0" / "gtk.css"

    # Outside sandbox -> all return False safely
    monkeypatch.setattr(
        "gnome_theme_manager.core.sandbox_bridge.is_in_flatpak_sandbox", lambda: False
    )
    assert host_copy_directory(src_dir, dst_dir) is False
    assert host_remove_path(dst_dir) is False
    assert host_symlink("/target", dst_file) is False
    assert host_copy_file(src_file, dst_file) is False

    # Inside sandbox -> unsafe paths rejected
    monkeypatch.setattr(
        "gnome_theme_manager.core.sandbox_bridge.is_in_flatpak_sandbox", lambda: True
    )
    monkeypatch.setattr("shutil.which", lambda cmd: "/usr/bin/flatpak-spawn")
    assert host_remove_path(Path("/usr/share/themes")) is False
    assert host_copy_directory(src_dir, Path("/etc/themes")) is False

    # Inside sandbox -> safe paths execute flatpak-spawn
    run_calls: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: object) -> object:
        run_calls.append(cmd)

        class _Res:
            returncode = 0

        return _Res()

    monkeypatch.setattr("subprocess.run", fake_run)
    assert host_remove_path(dst_dir) is True
    assert host_symlink("/usr/share/themes/Yaru/gtk.css", dst_file) is True
    assert host_copy_file(src_file, dst_file) is True
    assert all(c[:2] == ["flatpak-spawn", "--host"] for c in run_calls)


def test_safe_host_path_blocks_system_and_allows_leaf_symlinks(tmp_path: Path) -> None:
    """Verify _is_safe_host_path rejects system/root/home paths while allowing leaf symlinks to /usr."""
    assert _is_safe_host_path(Path("/")) is False
    assert _is_safe_host_path(Path("/usr/share/themes")) is False
    assert _is_safe_host_path(Path("/etc/passwd")) is False
    assert _is_safe_host_path(Path("relative/path")) is False
    assert _is_safe_host_path(Path.home().resolve()) is False

    # Leaf symlink inside user config pointing to /usr/share/... must be allowed
    cfg_dir = tmp_path / "gtk-4.0"
    cfg_dir.mkdir(parents=True)
    leaf_link = cfg_dir / "gtk.css"
    leaf_link.symlink_to("/usr/share/themes/Adwaita/gtk-4.0/gtk.css")
    assert _is_safe_host_path(leaf_link) is True


def test_ensure_self_flatpak_writable_override_upgrades_ro_and_preserves_custom(
    tmp_path: Path,
) -> None:
    """Verify per-app override upgrades stale :ro/bare tokens to :create while preserving custom tokens."""
    override_dir = tmp_path / ".local" / "share" / "flatpak" / "overrides"
    override_dir.mkdir(parents=True)
    app_override = override_dir / APP_FLATPAK_ID
    app_override.write_text(
        "[Context]\n"
        "filesystems=xdg-config/gtk-4.0:ro;~/.themes;~/MyCustomThemes:rw;\n",
        encoding="utf-8",
    )

    assert ensure_self_flatpak_writable_override(home_dir=tmp_path) is True

    content = app_override.read_text(encoding="utf-8")
    for required in SELF_FLATPAK_WRITABLE_FILESYSTEMS:
        assert required in content
    assert "xdg-config/gtk-4.0:ro" not in content
    assert "~/MyCustomThemes:rw" in content


def test_propagate_to_flatpak_in_sandbox_protects_self_override(tmp_path: Path) -> None:
    """Verify container propagation writes :ro to global AND :create to app override."""
    bridge = SandboxBridge()
    with (
        patch("shutil.which", return_value=None),
        patch("gnome_theme_manager.core.sandbox_bridge.is_in_flatpak_sandbox", return_value=True),
        patch("pathlib.Path.home", return_value=tmp_path),
    ):
        res = bridge.propagate_to_flatpak(gtk_theme="Nordic", icon_theme="Papirus")
        assert res.flatpak_success is True

    global_file = tmp_path / ".local" / "share" / "flatpak" / "overrides" / "global"
    self_file = tmp_path / ".local" / "share" / "flatpak" / "overrides" / APP_FLATPAK_ID
    assert global_file.is_file()
    assert self_file.is_file()

    global_txt = global_file.read_text(encoding="utf-8")
    self_txt = self_file.read_text(encoding="utf-8")
    assert "xdg-config/gtk-4.0:ro" in global_txt
    assert "xdg-config/gtk-4.0:create" in self_txt
    assert "~/.themes:create" in self_txt
    assert "~/.local/share/themes:create" in self_txt


def test_installer_libadwaita_symlinks_errno30_uses_host_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify _ensure_gtk4_libadwaita_symlinks does not crash with Errno 30 when dest_dir is read-only."""
    dest_dir = tmp_path / "InstalledOnHostTheme"
    dest_dir.mkdir(parents=True)
    (dest_dir / "libadwaita.css").write_text("/* libadw */", encoding="utf-8")
    (dest_dir / "libadwaita-dark.css").write_text("/* libadw dark */", encoding="utf-8")

    monkeypatch.setattr(
        "gnome_theme_manager.core.gnome_version.detect_gnome_version", lambda: (46, 0)
    )

    recorded_links: list[tuple[str, Path]] = []

    def fake_host_symlink(target: str, link_path: Path) -> bool:
        recorded_links.append((target, link_path))
        return True

    orig_mkdir = Path.mkdir

    def ro_mkdir(self: Path, *args: object, **kwargs: object) -> None:
        if self == dest_dir / "gtk-4.0":
            raise OSError(errno.EROFS, "Read-only file system", str(self))
        orig_mkdir(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "mkdir", ro_mkdir)
    monkeypatch.setattr(
        "gnome_theme_manager.core.sandbox_bridge.host_symlink", fake_host_symlink
    )

    # Must not raise OSError(30)
    ThemeInstaller._ensure_gtk4_libadwaita_symlinks(dest_dir)

    targets = [t for t, _ in recorded_links]
    assert "../libadwaita.css" in targets
    assert "../libadwaita-dark.css" in targets
    assert "libadwaita.css" in targets


def test_installer_uninstall_errno30_delegates_to_host_remove(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify ThemeInstaller.uninstall delegates removal to host_remove_path on Errno 30."""
    user_themes = tmp_path / "themes"
    theme_dir = user_themes / "ReadOnlyTheme"
    (theme_dir / "gtk-3.0").mkdir(parents=True)
    (theme_dir / "gtk-3.0" / "gtk.css").write_text("/* css */", encoding="utf-8")

    state_file = tmp_path / "state" / "theme_forks.json"
    monkeypatch.setattr("gnome_theme_manager.core.constants.THEME_FORKS_FILE", state_file)

    installer = ThemeInstaller(user_themes_dir=user_themes, user_icons_dir=tmp_path / "icons")

    orig_rmtree = shutil.rmtree

    def fail_ro_rmtree(path: Path | str, *args: object, **kwargs: object) -> None:
        if Path(path) == theme_dir:
            raise OSError(errno.EROFS, "Read-only file system", str(path))
        orig_rmtree(path, *args, **kwargs)  # type: ignore[arg-type]

    removed_via_host: list[Path] = []

    def fake_host_remove(p: Path) -> bool:
        removed_via_host.append(p)
        orig_rmtree(p)
        return True

    monkeypatch.setattr(shutil, "rmtree", fail_ro_rmtree)
    monkeypatch.setattr(
        "gnome_theme_manager.core.sandbox_bridge.host_remove_path", fake_host_remove
    )

    assert installer.uninstall("ReadOnlyTheme", ThemeType.GTK) is True
    assert removed_via_host == [theme_dir]
    assert not theme_dir.exists()


def test_gtk4_linker_readonly_config_and_backup_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify GTK4ThemeLinker falls back to STATE_DIR backups and host symlink/remove on EROFS."""
    state_dir = tmp_path / "state"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "ro_xdg_config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "ro_xdg_data"))
    monkeypatch.setattr("gnome_theme_manager.core.gtk4_linker.STATE_DIR", state_dir)
    monkeypatch.setattr(
        "gnome_theme_manager.core.gtk4_linker.is_in_flatpak_sandbox", lambda: True
    )
    monkeypatch.setattr("shutil.which", lambda cmd: "/usr/bin/flatpak-spawn")

    config_dir = tmp_path / "gtk-4.0"
    config_dir.mkdir(parents=True)
    # Pre-existing user gtk.css to trigger backup + restore flow
    (config_dir / "gtk.css").write_text("/* original user css */", encoding="utf-8")

    theme_dir = tmp_path / "themes" / "Nordic"
    (theme_dir / "gtk-4.0").mkdir(parents=True)
    (theme_dir / "gtk-4.0" / "gtk.css").write_text("/* nordic */", encoding="utf-8")

    linker = GTK4ThemeLinker(config_dir=config_dir)

    orig_mkdir = Path.mkdir
    orig_symlink_to = Path.symlink_to
    orig_unlink = Path.unlink
    orig_copy2 = shutil.copy2

    def mock_mkdir(self: Path, *args: object, **kwargs: object) -> None:
        if str(self).startswith(str(tmp_path / "ro_xdg_")) or self == config_dir:
            raise OSError(errno.EROFS, "Read-only file system", str(self))
        orig_mkdir(self, *args, **kwargs)  # type: ignore[arg-type]

    def mock_symlink_to(self: Path, target: Path | str, *args: object, **kwargs: object) -> None:
        if self.parent == config_dir:
            raise OSError(errno.EROFS, "Read-only file system", str(self))
        orig_symlink_to(self, target, *args, **kwargs)  # type: ignore[arg-type]

    def mock_unlink(self: Path, *args: object, **kwargs: object) -> None:
        if self.parent == config_dir:
            raise OSError(errno.EROFS, "Read-only file system", str(self))
        orig_unlink(self, *args, **kwargs)  # type: ignore[arg-type]

    def mock_copy2(src: Path | str, dst: Path | str, *args: object, **kwargs: object) -> object:
        if Path(dst).parent == config_dir:
            raise OSError(errno.EROFS, "Read-only file system", str(dst))
        return orig_copy2(src, dst, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "mkdir", mock_mkdir)
    monkeypatch.setattr(Path, "symlink_to", mock_symlink_to)
    monkeypatch.setattr(Path, "unlink", mock_unlink)
    monkeypatch.setattr(shutil, "copy2", mock_copy2)

    monkeypatch.setattr(
        "gnome_theme_manager.core.gtk4_linker.host_symlink",
        lambda target, dest: orig_symlink_to(dest, target) is None,
    )
    monkeypatch.setattr(
        "gnome_theme_manager.core.gtk4_linker.host_remove_path",
        lambda dest: orig_unlink(dest, missing_ok=True) is None,
    )
    monkeypatch.setattr(
        "gnome_theme_manager.core.gtk4_linker.host_copy_file",
        lambda src, dest: bool(orig_copy2(src, dest)),
    )

    assert linker.apply_override(theme_dir) is True
    assert (config_dir / "gtk.css").is_symlink()
    assert (state_dir / "gtk4_manifest.json").is_file()
    assert any((state_dir / "gtk4_backups").iterdir())

    # Remove override restores original user file via host_copy_file
    linker.remove_override()
    assert (config_dir / "gtk.css").is_file()
    assert not (config_dir / "gtk.css").is_symlink()
    assert "original user css" in (config_dir / "gtk.css").read_text(encoding="utf-8")


def test_theme_and_shell_fork_managers_errno30_host_bridge_coexistence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify GTK and Shell fork managers succeed via host bridge on EROFS without wiping each other."""
    base_theme = tmp_path / "system_themes" / "Yaru"
    (base_theme / "gtk-4.0").mkdir(parents=True)
    (base_theme / "gtk-4.0" / "gtk.css").write_text(
        "@define-color theme_bg_color #ffffff;", encoding="utf-8"
    )
    (base_theme / "gnome-shell").mkdir(parents=True)
    (base_theme / "gnome-shell" / "gnome-shell.css").write_text(
        "#panel { background-color: #000; }", encoding="utf-8"
    )

    ro_themes_dir = tmp_path / "ro_themes"
    ro_themes_dir.mkdir(parents=True)
    state_file = tmp_path / "state" / "theme_forks.json"

    # No writable alternate local directory -> forces host bridge path
    monkeypatch.setattr(
        "gnome_theme_manager.core.theme_forks.get_user_themes_dirs", lambda: [ro_themes_dir]
    )
    monkeypatch.setattr(
        "gnome_theme_manager.core.shell_editor.get_user_themes_dirs", lambda: [ro_themes_dir]
    )

    orig_copytree = shutil.copytree
    orig_rmtree = shutil.rmtree

    def fail_ro_copytree(src: Path | str, dst: Path | str, *args: object, **kwargs: object) -> Path:
        if str(dst).startswith(str(ro_themes_dir)):
            raise OSError(errno.EROFS, "Read-only file system", str(dst))
        return orig_copytree(src, dst, *args, **kwargs)  # type: ignore[arg-type]

    def fail_ro_rmtree(p: Path | str, *args: object, **kwargs: object) -> None:
        if str(p).startswith(str(ro_themes_dir)):
            raise OSError(errno.EROFS, "Read-only file system", str(p))
        orig_rmtree(p, *args, **kwargs)  # type: ignore[arg-type]

    def fake_host_copy(src: Path, dst: Path, clean_dest: bool = True) -> bool:
        if clean_dest and dst.exists():
            orig_rmtree(dst)
        dst.mkdir(parents=True, exist_ok=True)
        # Temporarily restore real copytree so recursive _copytree calls succeed on host simulation
        shutil.copytree = orig_copytree  # type: ignore[assignment]
        try:
            orig_copytree(src, dst, symlinks=True, dirs_exist_ok=True)
        finally:
            shutil.copytree = fail_ro_copytree  # type: ignore[assignment]
        return True

    def fake_host_rm(p: Path) -> bool:
        if p.exists():
            orig_rmtree(p)
        return True

    monkeypatch.setattr(shutil, "copytree", fail_ro_copytree)
    monkeypatch.setattr(shutil, "rmtree", fail_ro_rmtree)
    monkeypatch.setattr("gnome_theme_manager.core.theme_forks.host_copy_directory", fake_host_copy)
    monkeypatch.setattr("gnome_theme_manager.core.theme_forks.host_remove_path", fake_host_rm)
    monkeypatch.setattr("gnome_theme_manager.core.shell_editor.host_copy_directory", fake_host_copy)
    monkeypatch.setattr("gnome_theme_manager.core.shell_editor.host_remove_path", fake_host_rm)

    gtk_mgr = ThemeForkManager(user_themes_dir=ro_themes_dir, state_file=state_file)
    shell_mgr = ShellThemeForkManager(user_themes_dir=ro_themes_dir, state_file=state_file)

    gtk_fork = gtk_mgr.create_fork(
        base_theme_name="Yaru",
        base_theme_path=base_theme,
        custom_name="UnifiedCustom",
        colors={"theme_bg_color": "#112233"},
    )
    shell_fork = shell_mgr.create_shell_fork(
        base_theme_name="Yaru",
        base_theme_path=base_theme,
        custom_name="UnifiedCustom",
        colors={"panel_bg": "#445566"},
    )

    # Both GTK and Shell overrides must co-exist in the same fork folder
    assert gtk_fork.fork_path == shell_fork.fork_path
    assert (gtk_fork.fork_path / "gtk-4.0" / "gtk.css").is_file()
    assert "#112233" in (gtk_fork.fork_path / "gtk-4.0" / "gtk.css").read_text(encoding="utf-8")
    assert (shell_fork.fork_path / "gnome-shell" / "gnome-shell.css").is_file()
    assert "#445566" in (
        shell_fork.fork_path / "gnome-shell" / "gnome-shell.css"
    ).read_text(encoding="utf-8")
    index_txt = (gtk_fork.fork_path / "index.theme").read_text(encoding="utf-8")
    assert "GtkTheme=UnifiedCustom" in index_txt
    assert "GnomeShellTheme=UnifiedCustom" in index_txt

    # Revert on read-only FS must delegate to host_remove_path
    assert gtk_mgr.revert_fork("UnifiedCustom") is True
    assert not gtk_fork.fork_path.exists()


def test_propagate_to_snap_in_flatpak_sandbox_via_host_spawn_and_fs_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify propagate_to_snap inside Flatpak sandbox queries host snap or filesystem without 'Error querying Snap.'."""
    from gnome_theme_manager.core.sandbox_bridge import SandboxBridge

    bridge = SandboxBridge()
    (tmp_path / "snap").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    monkeypatch.setattr(
        "gnome_theme_manager.core.sandbox_bridge.is_in_flatpak_sandbox", lambda: True
    )

    # 1. flatpak-spawn available and host snap list succeeds
    monkeypatch.setattr(
        "shutil.which",
        lambda cmd: "/usr/bin/flatpak-spawn" if cmd == "flatpak-spawn" else None,
    )
    mock_ok = MagicMock(returncode=0, stdout="gtk-common-themes", stderr="")
    with patch("subprocess.run", return_value=mock_ok) as mock_run:
        res = bridge.propagate_to_snap(icon_theme="Fluent-dark")
        assert res.snap_success is True
        assert res.warnings == []
        mock_run.assert_called_once()
        assert mock_run.call_args[0][0][:2] == ["flatpak-spawn", "--host"]

    # 2. flatpak-spawn unavailable, fallback to ~/snap/gtk-common-themes on filesystem
    monkeypatch.setattr("shutil.which", lambda _cmd: None)
    (tmp_path / "snap" / "gtk-common-themes").mkdir(parents=True, exist_ok=True)
    res_fs = bridge.propagate_to_snap(icon_theme="Fluent-dark")
    assert res_fs.snap_success is True
    assert res_fs.warnings == []
    assert "Error querying Snap." not in " ".join(res_fs.snap_messages)


def test_sanitize_gtk4_css_variables(tmp_path: Path) -> None:
    """Verify sanitize_gtk4_css_variables converts GTK 4.16+ var(--foo-bar) to GTK 4.14 @foo_bar."""
    from gnome_theme_manager.core.gtk4_linker import sanitize_gtk4_css_variables

    css_file = tmp_path / "gtk.css"
    css_file.write_text(
        "button.color-button { background: var(--accent-bg-color); color: var( --window-fg-color ); }\n",
        encoding="utf-8",
    )
    assert sanitize_gtk4_css_variables(css_file) is True
    updated = css_file.read_text(encoding="utf-8")
    assert "var(--" not in updated
    assert "background: @accent_bg_color;" in updated
    assert "color: @window_fg_color;" in updated
    # Second run is a no-op
    assert sanitize_gtk4_css_variables(css_file) is False


