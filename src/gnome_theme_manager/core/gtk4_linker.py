# SPDX-License-Identifier: GPL-3.0-or-later

"""Symbolic link management module for GTK4 / Libadwaita themes.

In modern GNOME releases (42+ on Ubuntu 22.04 and 24.04), GTK4 and Libadwaita
applications no longer track the GSettings 'gtk-theme' key.
To apply custom themes to these applications, symbolic links must be created
in the user configuration directory `~/.config/gtk-4.0/`.
"""

import hashlib
import json
import logging
import os
import re
import shutil
import time
from pathlib import Path
from typing import Any

from .constants import GTK4_CONFIG_DIR, STATE_DIR
from .errors import ThemeApplyError, ThemeBackupError, ThemeRollbackError
from .sandbox_bridge import (
    host_copy_directory,
    host_copy_file,
    host_remove_path,
    host_symlink,
    is_in_flatpak_sandbox,
    is_readonly_os_error,
)

logger = logging.getLogger("gnome_theme_manager.core")


def sanitize_gtk4_css_variables(css_file: Path) -> bool:
    """Replace GTK 4.16+ var(--foo-bar) references with GTK 4.14-compatible @foo_bar tokens in user themes."""
    try:
        if not css_file.exists() and not css_file.is_symlink():
            return False
        real_path = css_file.resolve()
        if not real_path.is_file() or not os.access(real_path, os.W_OK):
            return False
        content = real_path.read_text(encoding="utf-8", errors="ignore")
        if "var(--" not in content:
            return False
        sanitized = re.sub(
            r"var\(\s*--([a-zA-Z0-9_-]+)\s*\)",
            lambda m: "@" + m.group(1).replace("-", "_"),
            content,
        )
        if sanitized != content:
            real_path.write_text(sanitized, encoding="utf-8")
            return True
    except Exception as err:
        logger.debug("Could not sanitize CSS variables in %s: %s", css_file, err)
    return False


class GTK4ThemeLinker:
    """Manages creation, removal, safe backup, and rollback of GTK4 / Libadwaita theme symlinks."""

    def __init__(self, config_dir: Path | None = None) -> None:
        """Initialize the GTK4 linker.

        Args:
            config_dir: Destination directory for GTK4 configuration
                        (default: ~/.config/gtk-4.0).
        """
        self.config_dir = config_dir if config_dir is not None else GTK4_CONFIG_DIR

        # Define XDG paths
        xdg_config = os.environ.get("XDG_CONFIG_HOME")
        if xdg_config and xdg_config.strip():
            self.config_root = Path(xdg_config).expanduser() / "gnome-theme-manager"
        else:
            self.config_root = Path.home() / ".config" / "gnome-theme-manager"

        self.manifest_path = self.config_root / "gtk4_manifest.json"
        self.state_dir = self.config_root / "state"

        xdg_data = os.environ.get("XDG_DATA_HOME")
        if xdg_data and xdg_data.strip():
            self.backup_root = Path(xdg_data).expanduser() / "gnome-theme-manager" / "backups"
        else:
            self.backup_root = Path.home() / ".local" / "share" / "gnome-theme-manager" / "backups"

    def _load_manifest(self) -> dict[str, Any]:
        """Load existing manifest. Returns a new empty dict if missing or corrupted."""
        candidates = [self.manifest_path, STATE_DIR / "gtk4_manifest.json"]
        manifest_file = next((p for p in candidates if p.is_file()), None)
        if manifest_file is None:
            return {"version": 1, "active_theme": None, "entries": {}}
        try:
            content = manifest_file.read_text(encoding="utf-8")
            data = json.loads(content)
            if not isinstance(data, dict) or data.get("version") != 1:
                return {"version": 1, "active_theme": None, "entries": {}}
            return data
        except Exception:
            return {"version": 1, "active_theme": None, "entries": {}}

    def _save_manifest(self, manifest: dict[str, Any]) -> None:
        """Save manifest atomically."""
        self._write_manifest_atomically(manifest)

    def _write_manifest_atomically(self, manifest: dict[str, Any]) -> None:
        """Write manifest file atomically using a temporary file, falling back to STATE_DIR on EROFS."""
        payload = json.dumps(manifest, indent=2, sort_keys=True)
        try:
            self.config_root.mkdir(parents=True, exist_ok=True)
            temp_file = self.manifest_path.with_suffix(".tmp")
            temp_file.write_text(payload, encoding="utf-8")
            temp_file.replace(self.manifest_path)
            return
        except OSError as err:
            if is_readonly_os_error(err):
                try:
                    fallback_manifest = STATE_DIR / "gtk4_manifest.json"
                    fallback_manifest.parent.mkdir(parents=True, exist_ok=True)
                    temp_fb = fallback_manifest.with_suffix(".tmp")
                    temp_fb.write_text(payload, encoding="utf-8")
                    temp_fb.replace(fallback_manifest)
                    return
                except Exception as fb_err:
                    raise ThemeApplyError(
                        f"Failed to save manifest atomically (fallback failed): {fb_err}"
                    ) from fb_err
            raise ThemeApplyError(f"Failed to save manifest atomically: {err}") from err
        except Exception as e:
            raise ThemeApplyError(f"Failed to save manifest atomically: {e}") from e

    def _fingerprint_entry(self, path: Path) -> str:
        """Compute hash fingerprint (SHA256) for a file, directory, or symlink."""
        if not path.exists() and not path.is_symlink():
            return "missing"

        if path.is_symlink():
            try:
                target = os.readlink(path)
                return f"symlink:{target}"
            except Exception:
                return "symlink_broken"

        h = hashlib.sha256()
        if path.is_file():
            try:
                with open(path, "rb") as f:
                    for chunk in iter(lambda: f.read(65536), b""):
                        h.update(chunk)
                return f"sha256:{h.hexdigest()}"
            except Exception:
                return "error"
        elif path.is_dir():
            try:
                for root, dirs, files in os.walk(path):
                    dirs.sort()
                    files.sort()
                    for file in files:
                        file_path = Path(root) / file
                        try:
                            rel_path = file_path.relative_to(path)
                            h.update(str(rel_path).encode("utf-8"))
                            with open(file_path, "rb") as f:
                                for chunk in iter(lambda: f.read(65536), b""):
                                    h.update(chunk)
                        except Exception:
                            pass
                return f"sha256:{h.hexdigest()}"
            except Exception:
                return "error"

        return "unknown"

    def _capture_entry(self, path: Path) -> dict[str, Any]:
        """Capture the filesystem entry state for the manifest."""
        if not path.exists() and not path.is_symlink():
            return {
                "kind": "missing",
                "managed_kind": "symlink",
                "target": None,
                "backup": None,
                "original_fingerprint": "missing",
                "managed_fingerprint": "missing",
            }

        kind = "file"
        target = None
        if path.is_symlink():
            kind = "symlink"
            target = os.readlink(path)
        elif path.is_dir():
            kind = "directory"

        fingerprint = self._fingerprint_entry(path)

        return {
            "kind": kind,
            "managed_kind": "symlink",
            "target": target,
            "backup": None,
            "original_fingerprint": fingerprint,
            "managed_fingerprint": None,
        }

    def _is_manager_owned(self, path: Path, entry: dict[str, Any]) -> bool:
        """Check if entry at `path` is unchanged and managed by us."""
        if not path.exists() and not path.is_symlink():
            return entry.get("kind") == "missing"

        current_fingerprint = self._fingerprint_entry(path)
        expected_fingerprint = entry.get("managed_fingerprint")

        # For symlinks, also verify the link target
        if path.is_symlink() and entry.get("managed_kind") == "symlink":
            try:
                current_target = os.readlink(path)
                expected_target = entry.get("target")
                if current_target == expected_target:
                    return True
                if current_target and expected_target:
                    c_norm = (
                        current_target.replace("/run/host", "", 1)
                        if current_target.startswith("/run/host")
                        else current_target
                    )
                    e_norm = (
                        expected_target.replace("/run/host", "", 1)
                        if expected_target.startswith("/run/host")
                        else expected_target
                    )
                    if c_norm == e_norm:
                        return True
                return False
            except Exception:
                return False

        return current_fingerprint == expected_fingerprint

    def _backup_entry(self, path: Path, name: str) -> Path:
        """Create a backup copy of entry in backup_root with fallback to STATE_DIR on EROFS."""
        target_backup_root = self.backup_root
        try:
            target_backup_root.mkdir(parents=True, exist_ok=True)
            target_backup_root.chmod(0o700)
        except OSError as mkdir_err:
            if is_readonly_os_error(mkdir_err):
                target_backup_root = STATE_DIR / "gtk4_backups"
                try:
                    target_backup_root.mkdir(parents=True, exist_ok=True)
                    target_backup_root.chmod(0o700)
                except Exception as fb_err:
                    raise ThemeBackupError(f"Failed to create backup of {path}: {fb_err}") from fb_err
            else:
                raise ThemeBackupError(f"Failed to create backup of {path}: {mkdir_err}") from mkdir_err

        try:
            timestamp = int(time.time() * 1000)
            backup_path = target_backup_root / f"{name}_{timestamp}"

            if path.is_symlink():
                target = os.readlink(path)
                backup_path.symlink_to(target)
            elif path.is_file():
                shutil.copy2(path, backup_path)
            elif path.is_dir():
                shutil.copytree(path, backup_path, symlinks=True)

            return backup_path
        except Exception as e:
            raise ThemeBackupError(f"Failed to create backup of {path}: {e}") from e

    @staticmethod
    def _symlink_with_host_fallback(link_target: str, dest_path: Path) -> None:
        """Create symlink locally or via Flatpak host bridge on read-only filesystem."""
        try:
            dest_path.symlink_to(link_target)
        except OSError as err:
            if is_readonly_os_error(err) and host_symlink(link_target, dest_path):
                return
            raise

    @staticmethod
    def _copy_with_host_fallback(source_path: Path, dest_path: Path) -> None:
        """Copy file or directory locally or via Flatpak host bridge on read-only filesystem."""
        try:
            if source_path.is_dir():
                shutil.copytree(source_path, dest_path, symlinks=True)
            else:
                shutil.copy2(source_path, dest_path)
        except (OSError, shutil.Error) as err:
            if is_readonly_os_error(err):
                ok = (
                    host_copy_directory(source_path, dest_path, clean_dest=True)
                    if source_path.is_dir()
                    else host_copy_file(source_path, dest_path)
                )
                if ok:
                    return
            raise

    def _restore_entry(self, entry: dict[str, Any], path: Path) -> None:
        """Restore original state of an entry."""
        try:
            self._safe_remove(path)

            kind = entry.get("kind", "missing")
            backup_file = entry.get("backup")

            if kind == "missing":
                return
            elif kind == "symlink":
                if backup_file:
                    bp = Path(backup_file)
                    if bp.is_symlink():
                        orig_target = os.readlink(bp)
                        self._symlink_with_host_fallback(orig_target, path)
                    else:
                        target = entry.get("target")
                        if target:
                            self._symlink_with_host_fallback(str(target), path)
                else:
                    target = entry.get("target")
                    if target:
                        self._symlink_with_host_fallback(str(target), path)
            elif kind == "file" and backup_file:
                bp = Path(backup_file)
                if bp.is_file():
                    self._copy_with_host_fallback(bp, path)
            elif kind == "directory" and backup_file:
                bp = Path(backup_file)
                if bp.is_dir():
                    self._copy_with_host_fallback(bp, path)
        except Exception as e:
            raise ThemeRollbackError(f"Error restoring {path}: {e}") from e

    def apply_override(self, theme_path: Path) -> bool:
        """Apply GTK4 override, safely backing up prior state and rolling back on failure."""
        gtk4_source = theme_path / "gtk-4.0"
        gtk3_source = theme_path / "gtk-3.0"
        libadwaita_source = theme_path / "libadwaita"

        source_dir: Path | None = None
        if gtk4_source.is_dir() and (
            (gtk4_source / "gtk.css").exists() or (gtk4_source / "libadwaita.css").exists()
        ):
            source_dir = gtk4_source
        elif libadwaita_source.is_dir() and (
            (libadwaita_source / "libadwaita.css").exists()
            or (libadwaita_source / "gtk.css").exists()
        ):
            source_dir = libadwaita_source
        elif (theme_path / "libadwaita.css").exists() or (theme_path / "gtk.css").exists():
            source_dir = theme_path
        elif gtk3_source.is_dir() and (gtk3_source / "gtk.css").exists():
            # Ensure GTK3 css is not an obsolete Adwaita stub that fails on GTK4
            try:
                css_content = (gtk3_source / "gtk.css").read_text(encoding="utf-8", errors="ignore")
                if "org/gtk/libgtk/theme/Adwaita" not in css_content:
                    source_dir = gtk3_source
            except Exception:
                pass

        if source_dir is None:
            self.remove_override()
            return False

        # Find dedicated libadwaita stylesheet if present
        libadwaita_file: Path | None = None
        if (source_dir / "libadwaita.css").exists():
            libadwaita_file = source_dir / "libadwaita.css"
        elif (theme_path / "gtk-4.0" / "libadwaita.css").exists():
            libadwaita_file = theme_path / "gtk-4.0" / "libadwaita.css"
        elif (theme_path / "libadwaita" / "libadwaita.css").exists():
            libadwaita_file = theme_path / "libadwaita" / "libadwaita.css"
        elif (theme_path / "libadwaita.css").exists():
            libadwaita_file = theme_path / "libadwaita.css"
        elif (source_dir / "gtk.css").exists():
            # Link libadwaita.css to gtk.css as well for modern Libadwaita applications
            libadwaita_file = source_dir / "gtk.css"

        libadwaita_dark_file: Path | None = None
        if (source_dir / "libadwaita-dark.css").exists():
            libadwaita_dark_file = source_dir / "libadwaita-dark.css"
        elif (theme_path / "gtk-4.0" / "libadwaita-dark.css").exists():
            libadwaita_dark_file = theme_path / "gtk-4.0" / "libadwaita-dark.css"
        elif (theme_path / "libadwaita" / "libadwaita-dark.css").exists():
            libadwaita_dark_file = theme_path / "libadwaita" / "libadwaita-dark.css"
        elif (theme_path / "libadwaita-dark.css").exists():
            libadwaita_dark_file = theme_path / "libadwaita-dark.css"
        elif (source_dir / "gtk-dark.css").exists():
            libadwaita_dark_file = source_dir / "gtk-dark.css"

        gtk_css_file: Path | None = None
        if (source_dir / "gtk.css").exists():
            gtk_css_file = source_dir / "gtk.css"
        elif libadwaita_file and libadwaita_file.exists():
            gtk_css_file = libadwaita_file

        manifest = self._load_manifest()
        entries = manifest.setdefault("entries", {})

        try:
            self.config_dir.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            if not (
                is_readonly_os_error(e)
                and is_in_flatpak_sandbox()
                and shutil.which("flatpak-spawn") is not None
            ):
                raise ThemeApplyError(f"Cannot create directory {self.config_dir}: {e}") from e
            logger.debug(
                "GTK4 config directory %s is read-only locally; delegating link creation to host",
                self.config_dir,
            )
        except Exception as e:
            raise ThemeApplyError(f"Cannot create directory {self.config_dir}: {e}") from e

        targets_to_process = {
            "gtk.css": gtk_css_file,
            "gtk-dark.css": source_dir / "gtk-dark.css"
            if (source_dir / "gtk-dark.css").exists()
            else (
                theme_path / "gtk-4.0" / "gtk-dark.css"
                if (theme_path / "gtk-4.0" / "gtk-dark.css").exists()
                else None
            ),
            "libadwaita.css": libadwaita_file,
            "libadwaita-dark.css": libadwaita_dark_file,
            "assets": source_dir / "assets"
            if (source_dir / "assets").exists()
            else (theme_path / "assets" if (theme_path / "assets").exists() else None),
        }

        for target_src in targets_to_process.values():
            if target_src is not None and target_src.suffix == ".css":
                sanitize_gtk4_css_variables(target_src)

        rollback_info: list[tuple[Path, dict[str, Any]]] = []
        new_entries = {}

        try:
            for name, source_file in targets_to_process.items():
                dest_path = self.config_dir / name
                existing_entry = entries.get(name)

                current_state = self._capture_entry(dest_path)

                needs_backup = False
                backup_path = None

                if current_state["kind"] != "missing":
                    if existing_entry:
                        if not self._is_manager_owned(dest_path, existing_entry):
                            needs_backup = True
                        else:
                            backup_path = existing_entry.get("backup")
                            if backup_path:
                                backup_path = Path(backup_path)
                    else:
                        needs_backup = True

                if needs_backup:
                    backup_path = self._backup_entry(dest_path, name)

                target_to_link = None
                if source_file:
                    target_to_link = source_file.resolve()
                    target_str = str(target_to_link)
                    if target_str.startswith("/run/host/"):
                        target_to_link = Path(target_str.replace("/run/host", "", 1))

                new_entry = {
                    "kind": current_state["kind"]
                    if needs_backup or not existing_entry
                    else existing_entry["kind"],
                    "managed_kind": "symlink",
                    "target": str(target_to_link) if target_to_link else None,
                    "backup": str(backup_path) if backup_path else None,
                    "original_fingerprint": current_state["original_fingerprint"]
                    if needs_backup or not existing_entry
                    else existing_entry["original_fingerprint"],
                    "managed_fingerprint": None,
                }

                rollback_info.append(
                    (
                        dest_path,
                        existing_entry
                        or {
                            "kind": "missing",
                            "managed_kind": "symlink",
                            "target": None,
                            "backup": None,
                            "original_fingerprint": "missing",
                            "managed_fingerprint": "missing",
                        },
                    )
                )

                if not source_file or not target_to_link:
                    self._safe_remove(dest_path)
                    new_entry["managed_fingerprint"] = "missing"
                    new_entries[name] = new_entry
                    continue

                self._safe_remove(dest_path)
                try:
                    dest_path.symlink_to(target_to_link)
                except OSError as sym_err:
                    if is_readonly_os_error(sym_err) and host_symlink(
                        str(target_to_link), dest_path
                    ):
                        pass
                    else:
                        self._copy_with_host_fallback(source_file, dest_path)

                new_entry["managed_fingerprint"] = self._fingerprint_entry(dest_path)
                new_entries[name] = new_entry

            manifest["active_theme"] = theme_path.name
            for k, v in entries.items():
                if k not in new_entries:
                    new_entries[k] = v
            manifest["entries"] = new_entries
            self._save_manifest(manifest)
            return True

        except Exception as e:
            logger.error("Error during apply_override, performing rollback: %s", e)
            for dest_path, old_entry in rollback_info:
                try:
                    self._restore_entry(old_entry, dest_path)
                except Exception as re:
                    raise ThemeRollbackError(
                        f"Partial rollback failed for {dest_path}: {re}"
                    ) from e
            raise ThemeApplyError(f"Failed to apply theme override: {e}") from e

    def remove_override(self) -> None:
        """Remove GTK4 override, cleanly restoring original user files."""
        manifest = self._load_manifest()
        entries = manifest.get("entries", {})
        new_entries = {}
        conflicts = []

        for name, entry in list(entries.items()):
            dest_path = self.config_dir / name

            if not dest_path.exists() and not dest_path.is_symlink():
                if entry.get("kind") != "missing":
                    try:
                        self._restore_entry(entry, dest_path)
                    except Exception as e:
                        logger.error("Error restoring %s: %s", name, e)
                continue

            if self._is_manager_owned(dest_path, entry):
                try:
                    self._restore_entry(entry, dest_path)
                except Exception as e:
                    logger.error("Error restoring %s: %s", name, e)
                    new_entries[name] = entry
            else:
                conflicts.append(name)
                new_entries[name] = entry

        if conflicts:
            manifest["entries"] = new_entries
            self._save_manifest(manifest)
            conflicts_str = ", ".join(conflicts)
            logger.warning(
                "Manual external modifications detected. The following items were preserved: %s",
                conflicts_str,
            )
        else:
            manifest["active_theme"] = None
            manifest["entries"] = {}
            self._save_manifest(manifest)

    def is_override_active(self) -> bool:
        """Check if GTK4 override is currently active and valid in ~/.config/gtk-4.0/."""
        target_css = self.config_dir / "gtk.css"
        target_valid = target_css.is_file()

        if not target_valid and target_css.is_symlink():
            try:
                raw_target = os.readlink(target_css)
                if raw_target.startswith("/run/host"):
                    host_target = Path(raw_target.replace("/run/host", "", 1))
                    target_valid = host_target.is_file()
                else:
                    flatpak_target = Path(f"/run/host{raw_target}")
                    target_valid = flatpak_target.is_file()
            except Exception:
                pass

        if not target_valid:
            return False

        # If secondary files exist as symlinks, verify they are not dangling
        for secondary_name in ("gtk-dark.css", "assets"):
            sec_path = self.config_dir / secondary_name
            if sec_path.is_symlink():
                sec_valid = sec_path.exists()
                if not sec_valid:
                    try:
                        r_target = os.readlink(sec_path)
                        if r_target.startswith("/run/host"):
                            sec_valid = Path(r_target.replace("/run/host", "", 1)).exists()
                        else:
                            sec_valid = Path(f"/run/host{r_target}").exists()
                    except Exception:
                        pass
                if not sec_valid:
                    return False

        manifest = self._load_manifest()
        entries = manifest.get("entries", {})
        if "gtk.css" not in entries:
            return True

        return self._is_manager_owned(target_css, entries["gtk.css"])

    def _safe_symlink(self, source: Path, target: Path) -> None:
        """Safely create a symlink, removing any prior file or link."""
        self._safe_remove(target)
        resolved = source.resolve()
        try:
            target.symlink_to(resolved)
        except OSError as sym_err:
            if is_readonly_os_error(sym_err) and host_symlink(str(resolved), target):
                return
            self._copy_with_host_fallback(source, target)

    @staticmethod
    def _safe_remove(path: Path) -> None:
        """Safely remove a file, symlink, or directory, falling back to host bridge on EROFS."""
        try:
            if path.is_symlink() or path.is_file():
                path.unlink(missing_ok=True)
            elif path.is_dir():
                shutil.rmtree(path)
        except OSError as err:
            if is_readonly_os_error(err) and host_remove_path(path):
                return
            if path.is_dir():
                shutil.rmtree(path, ignore_errors=True)
