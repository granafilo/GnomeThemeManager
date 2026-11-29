# SPDX-License-Identifier: GPL-3.0-or-later

"""Automatic theme propagation module for sandboxed GNOME applications.

On modern Linux distributions (particularly Ubuntu), many applications
(such as Firefox, Chromium, App Center) run inside sandboxed environments
managed by Flatpak or Snap.
"""

import configparser
import errno
import logging
import os
import shlex
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from gnome_theme_manager import _

from .errors import ThemeValidationError
from .models import (
    FlatpakRepairResult,
    FlatpakStatus,
    PropagationResult,
    SandboxStatus,
    WizardStepInfo,
    WizardStepResult,
)

if TYPE_CHECKING:
    from .extensions import ExtensionsManager
    from .os_detector import OSInfo

logger = logging.getLogger("gnome_theme_manager.core")


class _CaseSensitiveConfigParser(configparser.ConfigParser):
    """ConfigParser that preserves case sensitivity of option keys."""

    def optionxform(self, optionstr: str) -> str:
        return optionstr


KNOWN_SNAP_COMMON_THEMES: frozenset[str] = frozenset(
    {
        "adwaita",
        "adwaita-dark",
        "ambiance",
        "communitheme",
        "highcontrast",
        "highcontrastinverse",
        "mate",
        "mint-y",
        "mint-y-dark",
        "radiance",
        "yaru",
        "yaru-dark",
        "yaru-light",
        "yaru-bark",
        "yaru-bark-dark",
        "yaru-magenta",
        "yaru-magenta-dark",
        "yaru-olive",
        "yaru-olive-dark",
        "yaru-prussiangreen",
        "yaru-prussiangreen-dark",
        "yaru-purple",
        "yaru-purple-dark",
        "yaru-red",
        "yaru-red-dark",
        "yaru-sage",
        "yaru-sage-dark",
        "yaru-viridian",
        "yaru-viridian-dark",
    }
)

APP_FLATPAK_ID: str = "io.github.granafilo.ThemeManager"

DEFAULT_FLATPAK_FILESYSTEM_OVERRIDES: tuple[str, ...] = (
    "xdg-config/gtk-4.0:ro",
    "xdg-config/gtk-3.0:ro",
    "xdg-data/themes:ro",
    "xdg-data/icons:ro",
    "~/.local/share/themes:ro",
    "~/.local/share/icons:ro",
    "~/.themes:ro",
    "~/.icons:ro",
)

SELF_FLATPAK_WRITABLE_FILESYSTEMS: tuple[str, ...] = (
    "xdg-config/gtk-4.0:create",
    "xdg-config/gtk-3.0:create",
    "xdg-config/gnome-theme-manager:create",
    "xdg-data/themes:create",
    "xdg-data/icons:create",
    "xdg-data/gnome-theme-manager:create",
    "xdg-data/gnome-shell/extensions:create",
    "~/.config/gtk-4.0:create",
    "~/.config/gtk-3.0:create",
    "~/.config/gnome-theme-manager:create",
    "~/.local/share/themes:create",
    "~/.local/share/icons:create",
    "~/.local/share/gnome-theme-manager:create",
    "~/.local/share/gnome-shell/extensions:create",
    "~/.local/state/gnome-theme-manager:create",
    "~/.themes:create",
    "~/.icons:create",
)


def validate_theme_name(name: str) -> str:
    """Validate theme name according to security guidelines."""
    if not name:
        raise ThemeValidationError("Theme name cannot be empty.")
    if "/" in name or "\\" in name:
        raise ThemeValidationError("Theme name cannot contain slashes or backslashes.")
    if "\n" in name or "\r" in name:
        raise ThemeValidationError("Theme name cannot contain newline characters.")
    if any(ord(c) < 32 or ord(c) == 127 for c in name):
        raise ThemeValidationError("Theme name cannot contain control characters.")
    if name.startswith("-"):
        raise ThemeValidationError("Theme name cannot start with a hyphen.")
    return name


def is_in_flatpak_sandbox() -> bool:
    """Check if the current process is running inside a Flatpak sandbox."""
    return Path("/.flatpak-info").exists() or bool(os.environ.get("FLATPAK_ID"))


def wrap_host_command(cmd: list[str]) -> list[str]:
    """Wrap command with flatpak-spawn --host when executing inside a Flatpak sandbox.

    Args:
        cmd: List of command arguments.

    Returns:
        List of command arguments prefixed with flatpak-spawn --host if sandboxed.
    """
    if (
        is_in_flatpak_sandbox()
        and shutil.which("flatpak-spawn") is not None
        and cmd
        and cmd[0] != "flatpak-spawn"
    ):
        return ["flatpak-spawn", "--host", *cmd]
    return list(cmd)


def is_readonly_os_error(err: BaseException) -> bool:
    """Return True if an exception indicates a read-only filesystem or sandbox write block."""
    if isinstance(err, PermissionError):
        return True
    if isinstance(err, shutil.Error) and err.args:
        items = err.args[0]
        if isinstance(items, list) and items:
            joined = " ".join(str(it) for it in items).lower()
            return (
                "errno 30" in joined
                or "read-only file system" in joined
                or "errno 13" in joined
                or "permission denied" in joined
                or "errno 1]" in joined
                or "operation not permitted" in joined
            )
    if isinstance(err, OSError):
        return getattr(err, "errno", None) in (errno.EROFS, errno.EACCES, errno.EPERM)
    return False


_FORBIDDEN_HOST_PREFIXES: tuple[Path, ...] = (
    Path("/usr"),
    Path("/bin"),
    Path("/sbin"),
    Path("/etc"),
    Path("/lib"),
    Path("/lib64"),
    Path("/var"),
    Path("/boot"),
    Path("/proc"),
    Path("/sys"),
    Path("/dev"),
    Path("/opt"),
    Path("/run"),
)


def _is_safe_host_path(target_path: Path) -> bool:
    """Verify target_path is an absolute user/temp path and never a system or root directory."""
    if not target_path.is_absolute():
        return False
    try:
        # Resolve parent only so leaf symlinks (e.g. ~/.config/gtk-4.0/gtk.css -> /usr/share/...) are allowed
        candidate = target_path.parent.resolve() / target_path.name
    except OSError:
        return False

    home = Path.home().resolve()
    if candidate in (Path("/"), home):
        return False

    for forbidden in _FORBIDDEN_HOST_PREFIXES:
        if candidate == forbidden or candidate.is_relative_to(forbidden):
            return False

    return True


def ensure_self_flatpak_writable_override(home_dir: Path | None = None) -> bool:
    """Ensure io.github.granafilo.ThemeManager keeps :create permissions in per-app overrides.

    In Flatpak, `~/.local/share/flatpak/overrides/global` overrides the app's manifest `finish-args`.
    Writing `:ro` to `global` for other desktop apps would make GnomeThemeManager's own directories
    read-only on next launch unless countered by `~/.local/share/flatpak/overrides/<APP_ID>`.
    """
    base_home = (home_dir or Path.home()).expanduser()
    override_dir = base_home / ".local" / "share" / "flatpak" / "overrides"
    override_file = override_dir / APP_FLATPAK_ID

    def _base_prefix(spec: str) -> str:
        for suffix in (":create", ":rw", ":ro"):
            if spec.endswith(suffix):
                return spec[: -len(suffix)]
        return spec

    try:
        override_dir.mkdir(parents=True, exist_ok=True)
        parser = _CaseSensitiveConfigParser(interpolation=None)
        if override_file.is_file():
            try:
                parser.read(override_file, encoding="utf-8")
            except Exception:
                pass

        if not parser.has_section("Context"):
            parser.add_section("Context")

        existing_fs = parser.get("Context", "filesystems", fallback="")
        raw_tokens = [f.strip() for f in existing_fs.split(";") if f.strip()]
        managed_prefixes = {_base_prefix(req) for req in SELF_FLATPAK_WRITABLE_FILESYSTEMS}

        cleaned_list = [tok for tok in raw_tokens if _base_prefix(tok) not in managed_prefixes]
        for req in SELF_FLATPAK_WRITABLE_FILESYSTEMS:
            if req not in cleaned_list:
                cleaned_list.append(req)

        parser.set("Context", "filesystems", ";".join(cleaned_list) + ";")
        if not parser.has_section("Environment"):
            parser.add_section("Environment")
        parser.set("Environment", "GTK_THEME", "")
        with open(override_file, "w", encoding="utf-8") as f:
            parser.write(f)
        return True
    except Exception as err:
        logger.debug("Could not write self Flatpak override %s: %s", override_file, err)
        return False


def host_copy_directory(source_dir: Path, dest_dir: Path, clean_dest: bool = True) -> bool:
    """Stream source_dir to dest_dir on the host via flatpak-spawn tar pipe."""
    if not (is_in_flatpak_sandbox() and shutil.which("flatpak-spawn")):
        return False
    if not _is_safe_host_path(dest_dir):
        logger.warning("Refusing host_copy_directory to unsafe path: %s", dest_dir)
        return False
    try:
        tar_cmd = ["tar", "-cf", "-", "-C", str(source_dir), "."]
        clean_flag = "1" if clean_dest else "0"
        host_script = (
            'if [ "$2" = "1" ]; then rm -rf -- "$1"; fi && '
            'mkdir -p -- "$1" && tar -xf - -C "$1"'
        )
        host_cmd = [
            "flatpak-spawn",
            "--host",
            "sh",
            "-c",
            host_script,
            "sh",
            str(dest_dir),
            clean_flag,
        ]
        p_tar = subprocess.Popen(tar_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        p_host = subprocess.Popen(
            host_cmd,
            stdin=p_tar.stdout,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if p_tar.stdout:
            p_tar.stdout.close()
        _, err_host = p_host.communicate(timeout=30)
        p_tar.wait(timeout=5)
        if p_host.returncode != 0:
            logger.debug(
                "host_copy_directory failed for %s: %s",
                dest_dir,
                err_host.decode("utf-8", errors="ignore"),
            )
            return False
        return True
    except Exception as err:
        logger.debug("host_copy_directory exception for %s: %s", dest_dir, err)
        return False


def host_remove_path(target_path: Path) -> bool:
    """Remove a user file, symlink, or directory on the host via flatpak-spawn."""
    if not (is_in_flatpak_sandbox() and shutil.which("flatpak-spawn")):
        return False
    if not _is_safe_host_path(target_path):
        logger.warning("Refusing host_remove_path on unsafe path: %s", target_path)
        return False
    try:
        res = subprocess.run(
            ["flatpak-spawn", "--host", "rm", "-rf", "--", str(target_path)],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        return res.returncode == 0
    except Exception as err:
        logger.debug("host_remove_path exception for %s: %s", target_path, err)
        return False


def host_symlink(link_target: str, dest_path: Path) -> bool:
    """Create or replace a symbolic link on the host via flatpak-spawn."""
    if not (is_in_flatpak_sandbox() and shutil.which("flatpak-spawn")):
        return False
    if not _is_safe_host_path(dest_path):
        logger.warning("Refusing host_symlink on unsafe path: %s", dest_path)
        return False
    try:
        host_script = 'mkdir -p -- "$1" && rm -rf -- "$2" && ln -s -- "$3" "$2"'
        res = subprocess.run(
            [
                "flatpak-spawn",
                "--host",
                "sh",
                "-c",
                host_script,
                "sh",
                str(dest_path.parent),
                str(dest_path),
                link_target,
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        return res.returncode == 0
    except Exception as err:
        logger.debug("host_symlink exception for %s -> %s: %s", dest_path, link_target, err)
        return False


def host_copy_file(source_file: Path, dest_path: Path) -> bool:
    """Copy a single file from sandbox to host via flatpak-spawn stdin streaming."""
    if not (is_in_flatpak_sandbox() and shutil.which("flatpak-spawn")):
        return False
    if not _is_safe_host_path(dest_path):
        logger.warning("Refusing host_copy_file on unsafe path: %s", dest_path)
        return False
    try:
        data = source_file.read_bytes()
        host_script = 'mkdir -p -- "$1" && rm -rf -- "$2" && cat > "$2"'
        res = subprocess.run(
            [
                "flatpak-spawn",
                "--host",
                "sh",
                "-c",
                host_script,
                "sh",
                str(dest_path.parent),
                str(dest_path),
            ],
            input=data,
            capture_output=True,
            timeout=15,
            check=False,
        )
        return res.returncode == 0
    except Exception as err:
        logger.debug("host_copy_file exception for %s -> %s: %s", source_file, dest_path, err)
        return False


class SandboxBridge:
    """Propagates GNOME themes to sandboxed applications managed by Snap and Flatpak."""

    def __init__(self) -> None:
        """Initialize sandbox bridge."""
        logger.debug("Initializing SandboxBridge for Snap and Flatpak")

    def is_snap_available(self) -> bool:
        """Check if `snap` runtime or executable is available on system."""
        if shutil.which("snap") is not None:
            return True
        if is_in_flatpak_sandbox():
            return (
                (Path.home() / "snap").exists()
                or Path("/var/lib/snapd").exists()
                or Path("/snap").exists()
            )
        return False

    def is_flatpak_available(self) -> bool:
        """Check if `flatpak` runtime or executable is available on system."""
        if shutil.which("flatpak") is not None:
            return True
        return is_in_flatpak_sandbox()

    def _check_snap_gtk_common_themes_fs(self) -> bool:
        """Check if gtk-common-themes snap is present via host/container filesystem paths."""
        for candidate in (
            Path("/snap/gtk-common-themes"),
            Path("/run/host/snap/gtk-common-themes"),
            Path.home() / "snap" / "gtk-common-themes",
        ):
            if candidate.exists():
                return True
        for snaps_dir in (
            Path("/var/lib/snapd/snaps"),
            Path("/run/host/var/lib/snapd/snaps"),
        ):
            if snaps_dir.is_dir() and list(snaps_dir.glob("gtk-common-themes*")):
                return True
        return False

    def get_sandbox_status(self) -> SandboxStatus:
        """Retrieve diagnostic status of detected sandbox runtimes."""
        snap_avail = self.is_snap_available()
        flatpak_avail = self.is_flatpak_available()
        snap_gtk_common_installed = False
        flatpak_override_active = False

        if snap_avail:
            if shutil.which("snap") is not None:
                try:
                    res = subprocess.run(
                        ["snap", "list", "gtk-common-themes"],
                        capture_output=True,
                        text=True,
                        timeout=10,
                        check=False,
                    )
                    snap_gtk_common_installed = res.returncode == 0
                except (subprocess.SubprocessError, FileNotFoundError, OSError):
                    snap_gtk_common_installed = False
            elif is_in_flatpak_sandbox():
                if shutil.which("flatpak-spawn") is not None:
                    try:
                        res = subprocess.run(
                            ["flatpak-spawn", "--host", "snap", "list", "gtk-common-themes"],
                            capture_output=True,
                            text=True,
                            timeout=10,
                            check=False,
                        )
                        snap_gtk_common_installed = res.returncode == 0
                    except (subprocess.SubprocessError, FileNotFoundError, OSError):
                        snap_gtk_common_installed = False
                if not snap_gtk_common_installed:
                    snap_gtk_common_installed = self._check_snap_gtk_common_themes_fs()

        if flatpak_avail:
            can_run_flatpak = shutil.which("flatpak") is not None or (
                is_in_flatpak_sandbox() and shutil.which("flatpak-spawn") is not None
            )
            if can_run_flatpak:
                try:
                    res = subprocess.run(
                        wrap_host_command(["flatpak", "override", "--user", "--show"]),
                        capture_output=True,
                        text=True,
                        timeout=10,
                        check=False,
                    )
                    out_lower = res.stdout.lower()
                    flatpak_override_active = res.returncode == 0 and (
                        "gtk-4.0" in out_lower or "themes" in out_lower or "icons" in out_lower
                    )
                except (subprocess.SubprocessError, FileNotFoundError, OSError):
                    flatpak_override_active = False
            elif is_in_flatpak_sandbox():
                override_file = Path.home() / ".local/share/flatpak/overrides/global"
                if override_file.is_file():
                    try:
                        content = override_file.read_text(encoding="utf-8", errors="ignore").lower()
                        flatpak_override_active = (
                            "gtk-4.0" in content or "themes" in content or "icons" in content
                        )
                    except OSError:
                        flatpak_override_active = False

        return SandboxStatus(
            snap_available=snap_avail,
            flatpak_available=flatpak_avail,
            snap_gtk_common_themes_installed=snap_gtk_common_installed,
            flatpak_filesystem_override_active=flatpak_override_active,
        )

    def build_flatpak_command(
        self,
        app_id: str | None = None,
        gtk_theme: str | None = None,
        icon_theme: str | None = None,
        filesystems: list[str] | tuple[str, ...] | None = None,
    ) -> list[str]:
        """Construct flatpak override command argument list."""
        cmd = ["flatpak", "override", "--user"]
        if filesystems:
            for fs in filesystems:
                cmd.append(f"--filesystem={fs}")
        if gtk_theme:
            cmd.append(f"--env=GTK_THEME={gtk_theme}")
        if icon_theme:
            cmd.append(f"--env=ICON_THEME={icon_theme}")
        if app_id:
            cmd.append(app_id)
        return cmd

    def build_snap_command(
        self,
        app_name: str,
        gtk_theme: str | None = None,
        icon_theme: str | None = None,
    ) -> list[str]:
        """Construct snap command argument list."""
        return ["snap", "list", app_name]

    def _write_flatpak_global_override(
        self,
        gtk_theme: str | None = None,
        icon_theme: str | None = None,
    ) -> None:
        """Write or update ~/.local/share/flatpak/overrides/global directly."""
        override_dir = Path.home() / ".local/share" / "flatpak" / "overrides"
        override_dir.mkdir(parents=True, exist_ok=True)
        override_file = override_dir / "global"

        parser = _CaseSensitiveConfigParser(interpolation=None)
        if override_file.is_file():
            try:
                parser.read(override_file, encoding="utf-8")
            except Exception:
                pass

        if not parser.has_section("Context"):
            parser.add_section("Context")

        existing_fs = parser.get("Context", "filesystems", fallback="")
        fs_list = [f.strip() for f in existing_fs.split(";") if f.strip()]
        for req in DEFAULT_FLATPAK_FILESYSTEM_OVERRIDES:
            if req not in fs_list:
                fs_list.append(req)

        parser.set("Context", "filesystems", ";".join(fs_list) + ";")

        if gtk_theme or icon_theme:
            if not parser.has_section("Environment"):
                parser.add_section("Environment")
            if gtk_theme:
                parser.set("Environment", "GTK_THEME", gtk_theme)
            if icon_theme:
                parser.set("Environment", "ICON_THEME", icon_theme)

        with open(override_file, "w", encoding="utf-8") as f:
            parser.write(f)

        # Protect GnomeThemeManager's own sandbox from being downgraded to :ro by global overrides
        ensure_self_flatpak_writable_override()

    def propagate_to_flatpak(
        self,
        gtk_theme: str | None = None,
        icon_theme: str | None = None,
    ) -> PropagationResult:
        """Configure filesystem permissions and environment variables for Flatpak.

        Always returns a PropagationResult (capturing warnings on command failure/timeout
        without raising uncaught exceptions).
        """
        if not self.is_flatpak_available():
            logger.debug("Flatpak is not available on this system; propagation skipped.")
            return PropagationResult(
                flatpak_success=False,
                flatpak_messages=["Flatpak is not installed on this system."],
            )

        if gtk_theme:
            validate_theme_name(gtk_theme)
        if icon_theme:
            validate_theme_name(icon_theme)

        if shutil.which("flatpak") is not None:
            cmd = self.build_flatpak_command(
                filesystems=DEFAULT_FLATPAK_FILESYSTEM_OVERRIDES,
                gtk_theme=gtk_theme,
                icon_theme=icon_theme,
            )

            messages: list[str] = []
            warnings: list[str] = []
            has_error = False

            try:
                subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=True,
                )
            except subprocess.TimeoutExpired:
                warn_msg = "Timeout while executing Flatpak command."
                logger.warning(warn_msg)
                warnings.append(warn_msg)
                has_error = True
            except subprocess.CalledProcessError as err:
                err_msg = err.stderr.strip() if err.stderr else str(err)
                warn_msg = f"Error during Flatpak override: {err_msg}"
                logger.warning(warn_msg)
                warnings.append(warn_msg)
                has_error = True
            except (FileNotFoundError, OSError):
                warn_msg = "Unable to execute Flatpak command."
                logger.warning(warn_msg)
                warnings.append(warn_msg)
                has_error = True

            if not has_error:
                if is_in_flatpak_sandbox():
                    ensure_self_flatpak_writable_override()
                messages.append(
                    "Flatpak filesystem overrides and environment variables configured successfully."
                )

            return PropagationResult(
                flatpak_success=not has_error,
                flatpak_messages=messages,
                warnings=warnings,
            )

        # Container fallback (when running inside Flatpak sandbox without flatpak CLI)
        try:
            self._write_flatpak_global_override(gtk_theme=gtk_theme, icon_theme=icon_theme)
            return PropagationResult(
                flatpak_success=True,
                flatpak_messages=[
                    "Flatpak filesystem overrides and environment variables configured successfully."
                ],
                warnings=[],
            )
        except Exception as err:
            logger.warning("Error writing Flatpak override file: %s", err)
            return PropagationResult(
                flatpak_success=False,
                flatpak_messages=[],
                warnings=[f"Error during Flatpak override: {err}"],
            )

    def propagate_to_snap(
        self,
        gtk_theme: str | None = None,
        icon_theme: str | None = None,
    ) -> PropagationResult:
        """Verify theme compatibility with Snap infrastructure.

        Always returns a PropagationResult (capturing warnings without raising exceptions).
        """
        if not self.is_snap_available():
            logger.debug("Snap is not available on this system; check skipped.")
            return PropagationResult(
                snap_success=False,
                snap_messages=["Snap is not installed on this system."],
            )

        if gtk_theme:
            validate_theme_name(gtk_theme)
        if icon_theme:
            validate_theme_name(icon_theme)

        messages: list[str] = []
        warnings: list[str] = []

        gtk_common_installed = False
        cmd = self.build_snap_command("gtk-common-themes")
        if shutil.which("snap") is not None:
            try:
                res = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
                gtk_common_installed = res.returncode == 0
            except subprocess.TimeoutExpired:
                warn_msg = "Timeout querying 'gtk-common-themes' snap."
                logger.warning(warn_msg)
                warnings.append(warn_msg)
                return PropagationResult(
                    snap_success=False,
                    snap_messages=["Error querying Snap."],
                    warnings=warnings,
                )
            except Exception:
                warn_msg = "Error querying Snap."
                logger.warning(warn_msg)
                warnings.append(warn_msg)
                return PropagationResult(
                    snap_success=False,
                    snap_messages=["Error querying Snap."],
                    warnings=warnings,
                )
        elif is_in_flatpak_sandbox():
            if shutil.which("flatpak-spawn") is not None:
                try:
                    res = subprocess.run(
                        ["flatpak-spawn", "--host", *cmd],
                        capture_output=True,
                        text=True,
                        timeout=10,
                        check=False,
                    )
                    gtk_common_installed = res.returncode == 0
                except (subprocess.SubprocessError, FileNotFoundError, OSError):
                    gtk_common_installed = False
            if not gtk_common_installed:
                gtk_common_installed = self._check_snap_gtk_common_themes_fs()

        if not gtk_common_installed:
            warn_msg = (
                "Snap 'gtk-common-themes' is not installed. Snap applications "
                "might not display the selected visual theme correctly."
            )
            logger.info(warn_msg)
            warnings.append(warn_msg)
            return PropagationResult(
                snap_success=False,
                snap_messages=["Snap 'gtk-common-themes' is not present on this system."],
                warnings=warnings,
            )

        if gtk_theme:
            from .theme_snap_manager.detector import ThemeDetector

            detector = ThemeDetector()
            is_compat, _ = detector.check_theme_compatibility(gtk_theme)
            theme_norm = gtk_theme.strip().lower()

            if is_compat or theme_norm in KNOWN_SNAP_COMMON_THEMES:
                messages.append(
                    f"Theme '{gtk_theme}' is natively supported by gtk-common-themes in Snap."
                )
            else:
                warn_msg = (
                    f"Custom theme '{gtk_theme}' is not included in the standard "
                    f"'gtk-common-themes' snap package. Use Theme Snap Manager to compile a local Content Snap."
                )
                logger.info(warn_msg)
                warnings.append(warn_msg)
                messages.append(f"Custom theme '{gtk_theme}' (local Content Snap available).")
        else:
            messages.append("Snap gtk-common-themes verification completed successfully.")

        return PropagationResult(
            snap_success=True,
            snap_messages=messages,
            warnings=warnings,
        )

    def propagate_all(
        self,
        gtk_theme: str | None = None,
        icon_theme: str | None = None,
    ) -> PropagationResult:
        """Propagate themes to both Flatpak and Snap environments."""
        logger.info(
            "Starting theme propagation to Snap and Flatpak (gtk=%s, icon=%s)",
            gtk_theme,
            icon_theme,
        )

        flatpak_res = self.propagate_to_flatpak(gtk_theme=gtk_theme, icon_theme=icon_theme)
        snap_res = self.propagate_to_snap(gtk_theme=gtk_theme, icon_theme=icon_theme)

        consolidated_warnings = flatpak_res.warnings + snap_res.warnings

        return PropagationResult(
            flatpak_success=flatpak_res.flatpak_success,
            snap_success=snap_res.snap_success,
            flatpak_messages=flatpak_res.flatpak_messages,
            snap_messages=snap_res.snap_messages,
            warnings=consolidated_warnings,
        )

    def check_flatpak_status(
        self,
        user_mode: bool | None = None,
        extensions_manager: "ExtensionsManager | None" = None,
    ) -> FlatpakStatus:
        """Check status of Flatpak runtime, Flathub remote, Extension Manager, and User Themes.

        Args:
            user_mode: True to check user-specific scope, False for system-wide scope,
                or None to check both scopes.
            extensions_manager: Optional ExtensionsManager instance to test user-theme status.

        Returns:
            FlatpakStatus with detected availability flags.
        """
        flatpak_installed = self.is_flatpak_available()
        flathub_configured = False
        extension_manager_installed = False

        can_run_flatpak = shutil.which("flatpak") is not None or (
            is_in_flatpak_sandbox() and shutil.which("flatpak-spawn") is not None
        )

        if flatpak_installed and can_run_flatpak:
            # 1. Check Flathub remote
            remotes_cmd = ["flatpak", "remotes", "--columns=name"]
            if user_mode is True:
                remotes_cmd = ["flatpak", "remotes", "--user", "--columns=name"]
            elif user_mode is False:
                remotes_cmd = ["flatpak", "remotes", "--system", "--columns=name"]

            try:
                res = subprocess.run(
                    wrap_host_command(remotes_cmd),
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
                if res.returncode == 0:
                    configured_remotes = {
                        line.strip().lower() for line in res.stdout.splitlines() if line.strip()
                    }
                    flathub_configured = "flathub" in configured_remotes
            except (subprocess.SubprocessError, FileNotFoundError, OSError) as err:
                logger.debug("Error querying Flatpak remotes: %s", err)

            # 2. Check Extension Manager flatpak (check via ExtensionsManager, any-scope flatpak info, or native)
            if extensions_manager is not None:
                try:
                    extension_manager_installed = bool(
                        extensions_manager.is_extension_manager_installed()
                    )
                except Exception as err:
                    logger.debug("Error querying ExtensionsManager for Extension Manager: %s", err)

            if not extension_manager_installed:
                try:
                    # Check Flatpak info without scope restriction to detect both system-wide and user installations
                    res_info = subprocess.run(
                        wrap_host_command(["flatpak", "info", "com.mattjakeman.ExtensionManager"]),
                        capture_output=True,
                        text=True,
                        timeout=10,
                        check=False,
                    )
                    extension_manager_installed = res_info.returncode == 0
                except (subprocess.SubprocessError, FileNotFoundError, OSError) as err:
                    logger.debug("Error querying Extension Manager flatpak info: %s", err)

        # 3. Native Extension Manager binary fallback if not found in flatpak
        if not extension_manager_installed:
            if is_in_flatpak_sandbox() and shutil.which("flatpak-spawn") is not None:
                try:
                    res_which = subprocess.run(
                        ["flatpak-spawn", "--host", "which", "extension-manager"],
                        capture_output=True,
                        text=True,
                        timeout=5,
                        check=False,
                    )
                    extension_manager_installed = res_which.returncode == 0
                except (subprocess.SubprocessError, FileNotFoundError, OSError):
                    pass
            else:
                extension_manager_installed = shutil.which("extension-manager") is not None

        # 4. Check user-theme extension
        user_themes_enabled = False
        if extensions_manager is not None:
            try:
                user_themes_enabled = bool(extensions_manager.is_user_theme_enabled())
            except Exception as err:
                logger.debug("Error querying ExtensionsManager for user-themes: %s", err)
        else:
            try:
                from .extensions import ExtensionsManager

                ext_mgr = ExtensionsManager()
                user_themes_enabled = bool(ext_mgr.is_user_theme_enabled())
            except Exception as err:
                logger.debug("Error creating ExtensionsManager to check user-themes: %s", err)

        return FlatpakStatus(
            flatpak_installed=flatpak_installed,
            flathub_configured=flathub_configured,
            extension_manager_installed=extension_manager_installed,
            user_themes_enabled=user_themes_enabled,
        )

    def repair_flatpak(
        self,
        user_mode: bool = True,
        use_pkexec: bool = False,
        on_progress: Callable[[str], None] | None = None,
    ) -> FlatpakRepairResult:
        """Run `flatpak repair` for user or system installation with optional live progress callback.

        Args:
            user_mode: True to execute `flatpak repair --user`, False for `--system`.
            use_pkexec: If True (or if running system mode as non-root), prefix command with `pkexec`.
            on_progress: Optional callback invoked for each line of stdout/stderr.

        Returns:
            FlatpakRepairResult with execution status, returncode, and captured output.
        """
        can_run_flatpak = shutil.which("flatpak") is not None or (
            is_in_flatpak_sandbox() and shutil.which("flatpak-spawn") is not None
        )
        if not can_run_flatpak:
            return FlatpakRepairResult(
                success=False,
                command=[],
                output="Flatpak is not installed or available on this system.",
                returncode=-1,
                error_message="Flatpak executable not found.",
            )

        cmd: list[str] = []
        is_non_root = hasattr(os, "geteuid") and os.geteuid() != 0
        needs_pkexec = (not user_mode) and (use_pkexec or is_non_root)

        if needs_pkexec and (shutil.which("pkexec") is not None or is_in_flatpak_sandbox()):
            cmd.append("pkexec")

        cmd.extend(["flatpak", "repair"])
        if user_mode:
            cmd.append("--user")
        else:
            cmd.append("--system")

        exec_cmd = wrap_host_command(cmd)
        logger.info("Executing flatpak repair: %s", " ".join(exec_cmd))
        output_lines: list[str] = []

        try:
            process = subprocess.Popen(
                exec_cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )

            if process.stdout is not None:
                for raw_line in process.stdout:
                    line = raw_line.rstrip()
                    if not line:
                        continue
                    output_lines.append(line)
                    if on_progress is not None:
                        try:
                            on_progress(line)
                        except Exception as cb_err:
                            logger.debug("Error in on_progress callback: %s", cb_err)

            process.wait(timeout=300)
            success = process.returncode == 0
            full_output = "\n".join(output_lines)
            return FlatpakRepairResult(
                success=success,
                command=cmd,
                output=full_output,
                returncode=process.returncode,
                error_message=None if success else f"Process exited with code {process.returncode}",
            )
        except Exception as err:
            logger.error("Failed to execute flatpak repair: %s", err)
            return FlatpakRepairResult(
                success=False,
                command=cmd,
                output="\n".join(output_lines),
                returncode=-1,
                error_message=str(err),
            )

    def repair_and_propagate_flatpak(
        self,
        user_mode: bool = True,
        use_pkexec: bool = False,
        gtk_theme: str | None = None,
        icon_theme: str | None = None,
        on_progress: Callable[[str], None] | None = None,
    ) -> tuple[FlatpakRepairResult, PropagationResult]:
        """Repair Flatpak installation and subsequently propagate theme filesystem overrides.

        Args:
            user_mode: True for user scope, False for system scope.
            use_pkexec: Whether to use pkexec for system repair.
            gtk_theme: GTK theme name to propagate overrides for (None for current/defaults).
            icon_theme: Icon theme name to propagate overrides for (None for current/defaults).
            on_progress: Optional progress callback.

        Returns:
            Tuple of (FlatpakRepairResult, PropagationResult).
        """
        repair_res = self.repair_flatpak(
            user_mode=user_mode,
            use_pkexec=use_pkexec,
            on_progress=on_progress,
        )

        if on_progress is not None:
            on_progress("Configuring Flatpak filesystem overrides...")

        prop_res = self.propagate_to_flatpak(gtk_theme=gtk_theme, icon_theme=icon_theme)
        return repair_res, prop_res

    def get_wizard_steps(
        self,
        user_mode: bool = True,
        extensions_manager: "ExtensionsManager | None" = None,
        os_info: "OSInfo | None" = None,
    ) -> list[WizardStepInfo]:
        """Return guided dependency installation steps with system-tailored commands.

        Args:
            user_mode: True to check status in user scope, False for system-wide scope.
            extensions_manager: Optional ExtensionsManager instance.
            os_info: Optional OSInfo instance for package manager commands.

        Returns:
            List of WizardStepInfo instances.
        """
        from .os_detector import detect_os, get_install_command

        target_os = os_info or detect_os()
        status = self.check_flatpak_status(
            user_mode=user_mode, extensions_manager=extensions_manager
        )

        flatpak_sys_cmd = get_install_command("flatpak", os_info=target_os).replace(
            "sudo ", "pkexec "
        )
        user_theme_sys_cmd = (
            get_install_command("user-theme", os_info=target_os).replace("sudo ", "pkexec ")
            + " && gnome-extensions enable user-theme@gnome-shell-extensions.gcampax.github.com"
        )

        steps: list[WizardStepInfo] = [
            WizardStepInfo(
                step_id="install_flatpak",
                title=_("Install Flatpak"),
                description=_(
                    "Install the Flatpak package and sandbox container runtime for desktop applications."
                ),
                command_user=flatpak_sys_cmd,
                command_system=flatpak_sys_cmd,
                is_satisfied=status.flatpak_installed,
                requires_root_system=True,
            ),
            WizardStepInfo(
                step_id="add_flathub",
                title=_("Add Flathub Repository"),
                description=_(
                    "Add the official Flathub remote repository to access thousands of desktop applications."
                ),
                command_user="flatpak remote-add --if-not-exists --user flathub https://dl.flathub.org/repo/flathub.flatpakrepo",
                command_system="pkexec flatpak remote-add --if-not-exists flathub https://dl.flathub.org/repo/flathub.flatpakrepo",
                is_satisfied=status.flathub_configured,
                requires_root_system=True,
            ),
            WizardStepInfo(
                step_id="install_extension_manager",
                title=_("Install Extension Manager"),
                description=_(
                    "Install Extension Manager (com.mattjakeman.ExtensionManager) to browse and manage GNOME Shell extensions."
                ),
                command_user="flatpak install flathub com.mattjakeman.ExtensionManager -y",
                command_system="pkexec flatpak install flathub com.mattjakeman.ExtensionManager -y",
                is_satisfied=status.extension_manager_installed,
                requires_root_system=True,
            ),
            WizardStepInfo(
                step_id="enable_user_themes",
                title=_("Enable User Themes"),
                description=_(
                    "Enable the GNOME Shell extension required to apply custom Shell and top bar styles."
                ),
                command_user="gnome-extensions enable user-theme@gnome-shell-extensions.gcampax.github.com",
                command_system=user_theme_sys_cmd,
                is_satisfied=status.user_themes_enabled,
                requires_root_system=True,
            ),
        ]
        return steps

    def execute_wizard_step(
        self,
        step: WizardStepInfo,
        user_mode: bool = True,
        on_progress: Callable[[str], None] | None = None,
    ) -> WizardStepResult:
        """Execute the command for a wizard step with live line-by-line output streaming.

        Args:
            step: WizardStepInfo defining the step and commands.
            user_mode: True for user scope, False for system-wide scope.
            on_progress: Optional callback invoked for each line of stdout/stderr output.

        Returns:
            WizardStepResult containing success status, return code, and captured output.
        """
        raw_cmd = step.command_user if user_mode else step.command_system
        logger.info("Executing wizard step '%s': %s", step.step_id, raw_cmd)

        output_lines: list[str] = []
        overall_success = True
        last_returncode = 0
        error_msg: str | None = None

        # Split compound commands separated by &&
        subcommands = [sc.strip() for sc in raw_cmd.split("&&") if sc.strip()]

        for sc in subcommands:
            try:
                tokens = shlex.split(sc)
            except ValueError as val_err:
                msg = f"Invalid command syntax: {val_err}"
                output_lines.append(msg)
                if on_progress:
                    on_progress(msg)
                return WizardStepResult(
                    step_id=step.step_id,
                    success=False,
                    command=raw_cmd,
                    output="\n".join(output_lines),
                    returncode=-1,
                    error_message=msg,
                )

            if not tokens:
                continue

            prog_msg = f"> {' '.join(tokens)}"
            output_lines.append(prog_msg)
            if on_progress:
                on_progress(prog_msg)

            # Check if binary is present or can be dispatched via flatpak-spawn
            bin_name = tokens[0]
            if is_in_flatpak_sandbox():
                if shutil.which("flatpak-spawn") is None:
                    err = "flatpak-spawn is required to execute host commands from Flatpak sandbox."
                    output_lines.append(err)
                    if on_progress:
                        on_progress(err)
                    return WizardStepResult(
                        step_id=step.step_id,
                        success=False,
                        command=raw_cmd,
                        output="\n".join(output_lines),
                        returncode=127,
                        error_message=err,
                    )
                exec_tokens = wrap_host_command(tokens)
            else:
                if not shutil.which(bin_name):
                    err = f"Command '{bin_name}' is not installed on this system."
                    output_lines.append(err)
                    if on_progress:
                        on_progress(err)
                    return WizardStepResult(
                        step_id=step.step_id,
                        success=False,
                        command=raw_cmd,
                        output="\n".join(output_lines),
                        returncode=127,
                        error_message=err,
                    )
                exec_tokens = tokens

            try:
                process = subprocess.Popen(
                    exec_tokens,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    bufsize=1,
                )

                if process.stdout is not None:
                    for raw_line in process.stdout:
                        line = raw_line.rstrip()
                        if not line:
                            continue
                        output_lines.append(line)
                        if on_progress is not None:
                            try:
                                on_progress(line)
                            except Exception as cb_err:
                                logger.debug("Error in wizard progress callback: %s", cb_err)

                process.wait(timeout=300)
                last_returncode = process.returncode

                if last_returncode != 0:
                    overall_success = False
                    joined_out = "\n".join(output_lines).lower()
                    if (
                        last_returncode == 126
                        or "not authorized" in joined_out
                        or "dismissed" in joined_out
                    ):
                        error_msg = _("Authentication was cancelled or denied.")
                    else:
                        error_msg = _("Command failed with exit code {code}.").format(
                            code=last_returncode
                        )
                    break
            except Exception as proc_err:
                logger.error(
                    "Failed to execute wizard step '%s' subcommand '%s': %s",
                    step.step_id,
                    sc,
                    proc_err,
                )
                err_text = str(proc_err)
                output_lines.append(err_text)
                if on_progress:
                    on_progress(err_text)
                return WizardStepResult(
                    step_id=step.step_id,
                    success=False,
                    command=raw_cmd,
                    output="\n".join(output_lines),
                    returncode=-1,
                    error_message=err_text,
                )

        full_output = "\n".join(output_lines)
        return WizardStepResult(
            step_id=step.step_id,
            success=overall_success,
            command=raw_cmd,
            output=full_output,
            returncode=last_returncode,
            error_message=error_msg,
        )


def check_flatpak_status(
    user_mode: bool | None = None,
    extensions_manager: "ExtensionsManager | None" = None,
) -> FlatpakStatus:
    """Check status of Flatpak runtime, Flathub remote, Extension Manager, and User Themes."""
    bridge = SandboxBridge()
    return bridge.check_flatpak_status(
        user_mode=user_mode,
        extensions_manager=extensions_manager,
    )


def repair_flatpak(
    user_mode: bool = True,
    use_pkexec: bool = False,
    on_progress: Callable[[str], None] | None = None,
) -> FlatpakRepairResult:
    """Run `flatpak repair` using default SandboxBridge instance."""
    bridge = SandboxBridge()
    return bridge.repair_flatpak(
        user_mode=user_mode,
        use_pkexec=use_pkexec,
        on_progress=on_progress,
    )


def repair_and_propagate_flatpak(
    user_mode: bool = True,
    use_pkexec: bool = False,
    gtk_theme: str | None = None,
    icon_theme: str | None = None,
    on_progress: Callable[[str], None] | None = None,
) -> tuple[FlatpakRepairResult, PropagationResult]:
    """Repair Flatpak and propagate overrides using default SandboxBridge instance."""
    bridge = SandboxBridge()
    return bridge.repair_and_propagate_flatpak(
        user_mode=user_mode,
        use_pkexec=use_pkexec,
        gtk_theme=gtk_theme,
        icon_theme=icon_theme,
        on_progress=on_progress,
    )


def get_flatpak_wizard_steps(
    user_mode: bool = True,
    extensions_manager: "ExtensionsManager | None" = None,
    os_info: "OSInfo | None" = None,
) -> list[WizardStepInfo]:
    """Return guided installation wizard steps using default SandboxBridge instance."""
    bridge = SandboxBridge()
    return bridge.get_wizard_steps(
        user_mode=user_mode,
        extensions_manager=extensions_manager,
        os_info=os_info,
    )


def execute_wizard_step(
    step: WizardStepInfo,
    user_mode: bool = True,
    on_progress: Callable[[str], None] | None = None,
) -> WizardStepResult:
    """Execute guided installation wizard step using default SandboxBridge instance."""
    bridge = SandboxBridge()
    return bridge.execute_wizard_step(
        step=step,
        user_mode=user_mode,
        on_progress=on_progress,
    )
