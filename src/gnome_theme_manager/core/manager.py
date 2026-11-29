# SPDX-License-Identifier: GPL-3.0-or-later

"""Main Facade module orchestrating theme management in GNOME.

The `ThemeManager` class implements the Facade Pattern, serving as the
high-level entry point to consume all core package capabilities:
- Filesystem scanning and theme discovery (`ThemeScanner`)
- dconf/GSettings configuration read and write (`GSettingsClient`)
- GTK4 / Libadwaita symlink override management (`GTK4ThemeLinker`)
- Safe archive extraction and theme installation (`ThemeInstaller`)
- Profile and preset storage and management (`PresetManager`)
"""

import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .constants import GSETTINGS_COLOR_SCHEMES, GSETTINGS_KEY_COLOR_SCHEME
from .editor_draft import EditorDraftManager
from .errors import GSettingsUnavailableError, ThemeNotFoundError, ThemeValidationError
from .extension_backend import ExtensionBackend, get_extension_backend
from .extensions import ExtensionsManager
from .fallback import FallbackManager
from .fonts import FontConfig
from .global_themes import GlobalTheme, GlobalThemeManager
from .gsettings import GSettingsClient
from .gtk4_linker import GTK4ThemeLinker, sanitize_gtk4_css_variables
from .icon_fallback import IconFallbackResolver, IconResolutionResult
from .installer import ThemeInstaller
from .models import (
    ApplyResult,
    FlatpakRepairResult,
    FlatpakStatus,
    PropagationResult,
    SandboxStatus,
    SystemStatus,
    Theme,
    ThemeSet,
    ThemeType,
    WizardStepInfo,
    WizardStepResult,
)
from .presets import PresetManager
from .sandbox_bridge import SandboxBridge, ensure_self_flatpak_writable_override
from .sandbox_theme import SystemThemePreviewSession
from .scanner import ThemeScanner
from .shell_editor import ShellThemeForkManager
from .store_client import StoreCategory, StoreClient, StoreItem
from .terminal_palette import (
    TerminalPalette,
    TerminalProfileSummary,
    derive_terminal_palette_from_colors,
)
from .theme_editor import ThemeComposition, ThemeMixer
from .theme_forks import ThemeForkManager
from .theme_validator import ThemeValidationResult, ThemeValidator
from .wallpaper_color import WallpaperColorExtractor

logger = logging.getLogger("gnome_theme_manager.core")


class ThemeManager:
    """Facade coordinator class for all GNOME theme operations.

    Abstracts and decouples subsystem complexity (GSettings, Filesystem,
    Linker, Installer, Presets, GlobalThemes, SandboxBridge, ExtensionsManager,
    ThemeValidator, ThemeMixer, ThemeForkManager, FallbackManager), offering
    a clean, UI-independent, highly testable API with optional dependency injection.
    """

    def __init__(
        self,
        scanner: ThemeScanner | None = None,
        gsettings: GSettingsClient | None = None,
        gtk4_linker: GTK4ThemeLinker | None = None,
        installer: ThemeInstaller | None = None,
        presets: PresetManager | None = None,
        sandbox_bridge: SandboxBridge | None = None,
        extensions: ExtensionsManager | None = None,
        global_themes: GlobalThemeManager | None = None,
        validator: ThemeValidator | None = None,
        theme_mixer: ThemeMixer | None = None,
        theme_forks: ThemeForkManager | None = None,
        editor_drafts: EditorDraftManager | None = None,
        fallback_manager: FallbackManager | None = None,
        store_client: StoreClient | None = None,
        icon_resolver: IconFallbackResolver | None = None,
        extension_backend: ExtensionBackend | None = None,
    ) -> None:
        """Initialize ThemeManager with optional subsystem dependency injection.

        Args:
            scanner: Custom ThemeScanner instance (optional).
            gsettings: Custom GSettingsClient instance (optional).
            gtk4_linker: Custom GTK4ThemeLinker instance (optional).
            installer: Custom ThemeInstaller instance (optional).
            presets: Custom PresetManager instance (optional).
            sandbox_bridge: Custom SandboxBridge instance (optional).
            extensions: Custom ExtensionsManager instance (optional).
            global_themes: Custom GlobalThemeManager instance (optional).
            validator: Custom ThemeValidator instance (optional).
            theme_mixer: Custom ThemeMixer instance (optional).
            theme_forks: Custom ThemeForkManager instance (optional).
            editor_drafts: Custom EditorDraftManager instance (optional).
            fallback_manager: Custom FallbackManager instance (optional).
            store_client: Custom StoreClient instance (optional).
            icon_resolver: Custom IconFallbackResolver instance (optional).
            extension_backend: Custom ExtensionBackend instance (optional).
        """
        if Path("/.flatpak-info").is_file():
            ensure_self_flatpak_writable_override()

        self._scanner = scanner or ThemeScanner()
        self._gtk4_linker = gtk4_linker or GTK4ThemeLinker()
        for css_name in ("gtk.css", "gtk-dark.css", "libadwaita.css", "libadwaita-dark.css"):
            sanitize_gtk4_css_variables(self._gtk4_linker.config_dir / css_name)
        self._installer = installer or ThemeInstaller()
        self._presets = presets or PresetManager()
        self._sandbox = sandbox_bridge or SandboxBridge()
        self._extensions = extensions or ExtensionsManager()
        self._extension_backend = extension_backend
        self._validator = validator or ThemeValidator()
        self._store_client = store_client or StoreClient()
        self._icon_resolver = icon_resolver or IconFallbackResolver()
        self._theme_preview = SystemThemePreviewSession(
            get_current_themes_fn=self._get_current_themes_safe,
            apply_themes_fn=self.apply_themes,
        )

        # Protected initialization of GSettingsClient
        if gsettings is not None:
            self._gsettings: GSettingsClient | None = gsettings
        else:
            try:
                self._gsettings = GSettingsClient()
            except GSettingsUnavailableError as err:
                logger.warning("GSettingsClient could not be initialized: %s", err)
                self._gsettings = None

        self._fallback_manager = fallback_manager or FallbackManager(
            scanner=self._scanner,
            gsettings_client=self._gsettings,
        )

        self._global_themes = global_themes or GlobalThemeManager(
            scanner=self._scanner,
            current_themes_provider=self._get_current_themes_safe,
            validator=self._validator,
        )
        self._theme_mixer = theme_mixer or ThemeMixer(
            global_theme_manager=self._global_themes,
        )
        self._theme_forks = theme_forks or ThemeForkManager()
        self._shell_forks = ShellThemeForkManager()
        self._editor_drafts = editor_drafts or EditorDraftManager()
        self._wallpaper_colors = WallpaperColorExtractor(gsettings=self._gsettings)

    @property
    def store_client(self) -> StoreClient:
        """Return online store API client."""
        return self._store_client

    @property
    def editor_drafts(self) -> EditorDraftManager:
        """Return editor draft manager."""
        return self._editor_drafts

    @property
    def wallpaper_colors(self) -> WallpaperColorExtractor:
        """Return wallpaper adaptive color extractor."""
        return self._wallpaper_colors

    def get_wallpaper_palette(self, k: int = 5) -> list[str]:
        """Return dominant palette extracted from active desktop wallpaper."""
        return self._wallpaper_colors.get_current_wallpaper_palette(k=k)

    @property
    def theme_forks(self) -> ThemeForkManager:
        """Return theme fork manager."""
        return self._theme_forks

    @property
    def shell_forks(self) -> ShellThemeForkManager:
        """Return shell theme fork manager."""
        return self._shell_forks

    def _get_current_themes_safe(self) -> ThemeSet:
        """Helper to get current themes safely without raising exceptions."""
        try:
            return self.get_current_themes()
        except Exception:
            return ThemeSet()

    @property
    def theme_preview(self) -> SystemThemePreviewSession:
        """Return associated system theme preview session manager."""
        return self._theme_preview

    @property
    def is_preview_active(self) -> bool:
        """Return True if a system theme preview is currently active."""
        return self._theme_preview.is_preview_active

    def start_theme_preview(
        self,
        theme_name: str,
        component: ThemeType,
        also_apply_opposite: bool = False,
        apply_gtk4_override: bool = True,
        propagate_sandbox: bool = True,
    ) -> bool:
        """Start a live system-wide preview of a theme component.

        Args:
            theme_name: Name of theme to preview.
            component: Component category (GTK, ICON, CURSOR, SHELL).
            also_apply_opposite: If True, also preview complementary GTK/Shell theme if available.
            apply_gtk4_override: Whether to apply GTK4 override.
            propagate_sandbox: Whether to propagate to Flatpak and Snap.

        Returns:
            True if preview started successfully, False otherwise.
        """
        found = self._scanner.find_theme(theme_name, component)
        if not found:
            raise ThemeNotFoundError(
                f"Theme '{theme_name}' for component '{component}' was not found."
            )

        kwargs: dict[str, str | None] = {}
        if component == ThemeType.GTK:
            kwargs["gtk_theme"] = theme_name
            if also_apply_opposite:
                opposite_shell = self._scanner.find_theme(theme_name, ThemeType.SHELL)
                if (
                    opposite_shell
                    and self._validator.validate(opposite_shell.path, ThemeType.SHELL).valid
                ):
                    kwargs["shell_theme"] = theme_name
            elif self._theme_preview.is_preview_active and self._theme_preview.snapshot_themes:
                kwargs["shell_theme"] = self._theme_preview.snapshot_themes.shell_theme
        elif component == ThemeType.ICON:
            kwargs["icon_theme"] = theme_name
        elif component == ThemeType.CURSOR:
            kwargs["cursor_theme"] = theme_name
        elif component == ThemeType.SHELL:
            kwargs["shell_theme"] = theme_name
            if also_apply_opposite:
                opposite_gtk = self._scanner.find_theme(theme_name, ThemeType.GTK)
                if (
                    opposite_gtk
                    and self._validator.validate(opposite_gtk.path, ThemeType.GTK).valid
                ):
                    kwargs["gtk_theme"] = theme_name
            elif self._theme_preview.is_preview_active and self._theme_preview.snapshot_themes:
                kwargs["gtk_theme"] = self._theme_preview.snapshot_themes.gtk_theme

        theme_set = ThemeSet(**kwargs)
        gtk_theme_found = (
            found
            if component == ThemeType.GTK
            else self._scanner.find_theme(theme_name, ThemeType.GTK)
            if also_apply_opposite
            else None
        )
        theme_path = gtk_theme_found.path if gtk_theme_found else None

        return self._theme_preview.start_preview(
            theme_set,
            theme_path=theme_path,
            apply_gtk4_override=apply_gtk4_override,
            propagate_sandbox=propagate_sandbox,
            force=True,
        )

    def commit_theme_preview(self) -> bool:
        """Permanently commit the currently previewed theme to the system."""
        return self._theme_preview.commit_preview()

    def cancel_theme_preview(self) -> bool:
        """Cancel the preview and roll back the system to the original theme state."""
        orig_gtk_path: Path | None = None
        if self._theme_preview.is_preview_active and self._theme_preview._snapshot_themes:
            orig_gtk_name = self._theme_preview._snapshot_themes.gtk_theme
            if orig_gtk_name:
                found_orig = self._scanner.find_theme(orig_gtk_name, ThemeType.GTK)
                if found_orig:
                    orig_gtk_path = found_orig.path

        return self._theme_preview.cancel_preview(snapshot_theme_path=orig_gtk_path)

    def preview_gtk_theme(self, theme_name: str) -> bool:
        """Compatibility alias for start_theme_preview with GTK."""
        return self.start_theme_preview(theme_name, ThemeType.GTK)

    def revert_gtk_theme_preview(self) -> bool:
        """Compatibility alias for cancel_theme_preview."""
        return self.cancel_theme_preview()

    @property
    def scanner(self) -> ThemeScanner:
        """Return associated theme scanner."""
        return self._scanner

    @property
    def gsettings(self) -> GSettingsClient | None:
        """Return associated GSettings client (None if unavailable)."""
        return self._gsettings

    def reload_gsettings(self) -> None:
        """Re-initialize GSettings client to refresh schema cache after extension enablement."""
        if self._gsettings is not None:
            try:
                self._gsettings = GSettingsClient(
                    schema_name=self._gsettings.schema_name,
                    shell_schema_name=self._gsettings.shell_schema_name,
                    custom_schema_dirs=self._gsettings.custom_schema_dirs,
                )
            except Exception as err:
                logger.warning("Failed to reload GSettings client: %s", err)

    @property
    def gtk4_linker(self) -> GTK4ThemeLinker:
        """Return associated GTK4 linker."""
        return self._gtk4_linker

    @property
    def installer(self) -> ThemeInstaller:
        """Return associated theme installer."""
        return self._installer

    @property
    def presets(self) -> PresetManager:
        """Return associated preset manager."""
        return self._presets

    @property
    def sandbox(self) -> SandboxBridge:
        """Return associated sandbox bridge."""
        return self._sandbox

    @property
    def extensions(self) -> ExtensionsManager:
        """Return associated GNOME Shell extensions manager."""
        return self._extensions

    @property
    def extension_backend(self) -> ExtensionBackend:
        """Return associated GNOME Shell extensions backend."""
        if self._extension_backend is None:
            self._extension_backend = get_extension_backend(
                backend_type="rest", extensions_manager=self._extensions
            )
        return self._extension_backend

    @property
    def global_themes(self) -> GlobalThemeManager:
        """Return associated global theme manager."""
        return self._global_themes

    @property
    def fallback_manager(self) -> FallbackManager:
        """Return associated fallback manager."""
        return self._fallback_manager

    @property
    def validator(self) -> ThemeValidator:
        """Return associated theme validator."""
        return self._validator

    @property
    def icon_resolver(self) -> IconFallbackResolver:
        """Return associated cascading icon fallback resolver."""
        return self._icon_resolver

    def resolve_icon(
        self,
        icon_name: str,
        icon_theme: Any = None,
        theme_name: str | None = None,
    ) -> IconResolutionResult:
        """Resolve an icon using the 3-level cascading fallback system.

        Args:
            icon_name: Name of requested icon.
            icon_theme: Optional Gtk.IconTheme instance.
            theme_name: Optional icon theme name.

        Returns:
            IconResolutionResult with resolved icon and resolution level.
        """
        return self._icon_resolver.resolve(icon_name, icon_theme=icon_theme, theme_name=theme_name)

    def validate_theme(self, theme_path: Path, theme_type: ThemeType) -> ThemeValidationResult:
        """Validate structural integrity and compliance of a theme.

        Args:
            theme_path: Directory path of the theme to inspect.
            theme_type: Theme category (GTK, ICON, CURSOR, SHELL).

        Returns:
            ThemeValidationResult containing validity flag and warnings.
        """
        return self._validator.validate(theme_path, theme_type)

    def _ensure_gsettings(self) -> GSettingsClient:
        """Ensure GSettingsClient is available and return it.

        Raises:
            GSettingsUnavailableError: If GSettings is unavailable in current environment.
        """
        if self._gsettings is None:
            raise GSettingsUnavailableError(
                "GSettings is not available in this environment. "
                "Ensure you are running on GNOME and that PyGObject (Gio) is installed."
            )
        return self._gsettings

    # -------------------------------------------------------------------------
    # System Inspection and Diagnostics
    # -------------------------------------------------------------------------

    def get_current_themes(self) -> ThemeSet:
        """Retrieve active theme configuration from GNOME desktop.

        Returns:
            ThemeSet instance containing active values.

        Raises:
            GSettingsUnavailableError: If GSettings is unavailable.
        """
        client = self._ensure_gsettings()
        current = client.get_current()
        logger.debug("Retrieved active themes: %s", current)
        return current

    def get_system_status(self) -> SystemStatus:
        """Inspect and return current desktop environment compatibility and state.

        Returns:
            SystemStatus instance containing GSettings, extensions, paths, and sandbox info.
        """
        client = None
        try:
            client = self.gsettings
        except GSettingsUnavailableError:
            pass

        gsettings_avail = client is not None
        ext_enabled = bool(self._extensions and self._extensions.is_user_theme_enabled())
        gsettings_shell = bool(client and client.is_shell_theme_supported)
        shell_supported = gsettings_avail and (gsettings_shell or ext_enabled)

        color_scheme_supported = False
        if client and hasattr(client, "_has_key") and hasattr(client, "_settings"):
            color_scheme_supported = client._has_key(client._settings, GSETTINGS_KEY_COLOR_SCHEME)

        sandbox_stat = self._sandbox.get_sandbox_status()
        gtk4_override_stat = self._gtk4_linker.is_override_active()

        override_status = None
        if client:
            override_status = client.detect_gtk4_override()

        from .gnome_version import (
            detect_gnome_version_string,
            is_gnome_50_plus,
        )

        gnome_ver = detect_gnome_version_string()
        is_50_plus = is_gnome_50_plus()

        return SystemStatus(
            gsettings_available=gsettings_avail,
            shell_theme_supported=shell_supported,
            color_scheme_supported=color_scheme_supported,
            user_themes_path=self._installer.user_themes_dir,
            user_icons_path=self._installer.user_icons_dir,
            sandbox_status=sandbox_stat,
            gtk4_override_active=gtk4_override_stat,
            gtk4_override_status=override_status,
            gnome_version=gnome_ver,
            is_gnome_50_plus=is_50_plus,
        )

    def get_gnome_version(self) -> tuple[int, int] | None:
        """Detect and return GNOME major and minor version."""
        from .gnome_version import detect_gnome_version

        return detect_gnome_version()

    def get_gnome_version_string(self) -> str:
        """Detect and return GNOME version string."""
        from .gnome_version import detect_gnome_version_string

        return detect_gnome_version_string()

    def is_gnome_50_plus(self) -> bool:
        """Return True if running on GNOME 50 or higher."""
        from .gnome_version import is_gnome_50_plus

        return is_gnome_50_plus()

    def get_required_theme_structure(self) -> dict[str, Any]:
        """Return required theme structure based on detected GNOME version."""
        from .gnome_version import get_required_theme_structure

        return get_required_theme_structure()

    def get_sandbox_status(self) -> SandboxStatus:
        """Return diagnostic status of sandbox runtimes (Flatpak and Snap).

        Returns:
            SandboxStatus instance.
        """
        return self._sandbox.get_sandbox_status()

    def check_flatpak_status(self, user_mode: bool | None = None) -> FlatpakStatus:
        """Check status of Flatpak runtime, Flathub, Extension Manager, and User Themes.

        Args:
            user_mode: True to check user-specific scope, False for system-wide scope,
                or None to check both scopes.

        Returns:
            FlatpakStatus with detected availability flags.
        """
        return self._sandbox.check_flatpak_status(
            user_mode=user_mode,
            extensions_manager=self._extensions,
        )

    def repair_flatpak(
        self,
        user_mode: bool = True,
        use_pkexec: bool = False,
        on_progress: Callable[[str], None] | None = None,
    ) -> FlatpakRepairResult:
        """Execute flatpak repair with optional progress reporting."""
        return self._sandbox.repair_flatpak(
            user_mode=user_mode,
            use_pkexec=use_pkexec,
            on_progress=on_progress,
        )

    def repair_and_propagate_flatpak(
        self,
        user_mode: bool = True,
        use_pkexec: bool = False,
        gtk_theme: str | None = None,
        icon_theme: str | None = None,
        on_progress: Callable[[str], None] | None = None,
    ) -> tuple[FlatpakRepairResult, PropagationResult]:
        """Repair Flatpak installation and propagate theme overrides."""
        return self._sandbox.repair_and_propagate_flatpak(
            user_mode=user_mode,
            use_pkexec=use_pkexec,
            gtk_theme=gtk_theme,
            icon_theme=icon_theme,
            on_progress=on_progress,
        )

    def get_flatpak_wizard_steps(
        self,
        user_mode: bool = True,
    ) -> list[WizardStepInfo]:
        """Return guided installation wizard steps with system-tailored commands."""
        return self._sandbox.get_wizard_steps(
            user_mode=user_mode,
            extensions_manager=self._extensions,
        )

    def execute_wizard_step(
        self,
        step: WizardStepInfo,
        user_mode: bool = True,
        on_progress: Callable[[str], None] | None = None,
    ) -> WizardStepResult:
        """Execute a guided installation step with live progress reporting."""
        return self._sandbox.execute_wizard_step(
            step=step,
            user_mode=user_mode,
            on_progress=on_progress,
        )

    def propagate_sandbox(
        self,
        gtk_theme: str | None = None,
        icon_theme: str | None = None,
    ) -> PropagationResult:
        """Propagate active (or specified) themes to Flatpak and Snap environments.

        Does not require elevated privileges or auto-install packages.
        Grants filesystem overrides for Flatpak and verifies compatibility for Snap.

        Args:
            gtk_theme: Optional GTK theme name (if None, attempts to use active theme).
            icon_theme: Optional icon pack name (if None, attempts to use active theme).

        Returns:
            PropagationResult instance with messages, status, and warnings.
        """
        if gtk_theme is None or icon_theme is None:
            try:
                current = self.get_current_themes()
                gtk_theme = gtk_theme or current.gtk_theme
                icon_theme = icon_theme or current.icon_theme
            except GSettingsUnavailableError:
                logger.debug(
                    "GSettings unavailable to determine active themes for sandbox propagation."
                )

        return self._sandbox.propagate_all(gtk_theme=gtk_theme, icon_theme=icon_theme)

    def list_themes(
        self,
        theme_type: ThemeType | None = None,
        user_only: bool = False,
    ) -> list[Theme]:
        """List themes installed on the system, with optional filters.

        Args:
            theme_type: Specific theme type filter (GTK, ICON, CURSOR, SHELL) or None for all.
            user_only: If True, include only user-installed themes.

        Returns:
            Sorted list of detected Theme objects.
        """
        themes: list[Theme]
        if theme_type == ThemeType.GTK:
            themes = self._scanner.scan_gtk_themes(user_only=user_only)
        elif theme_type == ThemeType.ICON:
            themes = self._scanner.scan_icon_themes(user_only=user_only)
        elif theme_type == ThemeType.CURSOR:
            themes = self._scanner.scan_cursor_themes(user_only=user_only)
        elif theme_type == ThemeType.SHELL:
            themes = self._scanner.scan_shell_themes(user_only=user_only)
        else:
            themes = self._scanner.scan_all(user_only=user_only)

        return sorted(themes, key=lambda t: (t.theme_type.value, t.name.lower()))

    def invalidate_themes_cache(self) -> None:
        """Invalidate scanner and validator caches so next theme list call rescans the filesystem."""
        if hasattr(self._scanner, "invalidate_cache"):
            self._scanner.invalidate_cache()
        if hasattr(self._validator, "invalidate_cache"):
            self._validator.invalidate_cache()

    def find_theme(self, name: str, theme_type: ThemeType) -> Theme | None:
        """Find a specific theme by name and type on the filesystem.

        Args:
            name: Theme name to find.
            theme_type: Theme type.

        Returns:
            Matching Theme object or None if not found.
        """
        return self._scanner.find_theme(name=name, theme_type=theme_type)

    # -------------------------------------------------------------------------
    # Apply Themes and Presets
    # -------------------------------------------------------------------------

    def apply_themes(
        self,
        theme_set: ThemeSet,
        apply_gtk4_override: bool = True,
        propagate_sandbox: bool = True,
        force: bool = False,
        use_fallback: bool = True,
        fonts: FontConfig | None = None,
    ) -> ApplyResult:
        """Validate and apply a set of themes to the GNOME desktop.

        Verifies physical presence of themes prior to modifying GSettings. If a theme
        is missing and use_fallback=True, applies configured fallback theme with an info warning.
        Optionally applies GTK4 / Libadwaita symlinks and propagates configuration to Snap and Flatpak.

        Args:
            theme_set: Theme set to apply.
            apply_gtk4_override: If True, apply symlinks in ~/.config/gtk-4.0 for GTK themes.
            propagate_sandbox: If True, propagate GTK themes and icon packs to Flatpak and Snap.
            force: If True, bypass ThemeValidationError and apply anyway with warnings.
            use_fallback: If True, fallback to user-configured default theme if missing instead of failing.

        Returns:
            ApplyResult containing applied components and warnings.

        Raises:
            ThemeNotFoundError: If a specified theme does not exist and use_fallback is False.
            ValueError: If color scheme is unsupported.
            GSettingsUnavailableError: If GSettings is unavailable.
        """
        logger.info(
            "Theme apply requested: %s (gtk4_override=%s, propagate_sandbox=%s, force=%s, use_fallback=%s)",
            theme_set,
            apply_gtk4_override,
            propagate_sandbox,
            force,
            use_fallback,
        )
        client = self._ensure_gsettings()
        warnings: list[str] = []

        gtk_to_apply = theme_set.gtk_theme
        icon_to_apply = theme_set.icon_theme
        cursor_to_apply = theme_set.cursor_theme
        shell_to_apply = theme_set.shell_theme

        # 1. GTK Theme resolution & validation
        found_gtk: Theme | None = None
        if gtk_to_apply is not None:
            found_gtk = self._scanner.find_theme(gtk_to_apply, ThemeType.GTK)
            if not found_gtk:
                if use_fallback:
                    fb_theme = self._fallback_manager.resolve_fallback_for_component(ThemeType.GTK)
                    warnings.append(
                        f"GTK theme '{gtk_to_apply}' not found; fallback in use: '{fb_theme}'."
                    )
                    gtk_to_apply = fb_theme
                    found_gtk = self._scanner.find_theme(fb_theme, ThemeType.GTK)
                else:
                    raise ThemeNotFoundError(
                        f"GTK theme '{gtk_to_apply}' was not found on the system."
                    )

            if found_gtk is not None:
                gtk_val = self._validator.validate(found_gtk.path, ThemeType.GTK)
                if not gtk_val.valid:
                    warn_msg = (
                        "; ".join(gtk_val.warnings) or "Theme structure is incomplete or invalid."
                    )
                    if force:
                        warnings.append(f"GTK theme '{gtk_to_apply}' is incomplete: {warn_msg}")
                    else:
                        raise ThemeValidationError(
                            f"GTK theme '{gtk_to_apply}' is invalid: {warn_msg}"
                        )
                elif gtk_val.warnings:
                    warnings.extend(gtk_val.warnings)

        # 2. Icon Theme resolution & validation
        if icon_to_apply is not None:
            found_icon = self._scanner.find_theme(icon_to_apply, ThemeType.ICON)
            if not found_icon:
                if use_fallback:
                    fb_icon = self._fallback_manager.resolve_fallback_for_component(ThemeType.ICON)
                    warnings.append(
                        f"Icon theme '{icon_to_apply}' not found; fallback in use: '{fb_icon}'."
                    )
                    icon_to_apply = fb_icon
                    found_icon = self._scanner.find_theme(fb_icon, ThemeType.ICON)
                else:
                    raise ThemeNotFoundError(
                        f"Icon theme '{icon_to_apply}' was not found on the system."
                    )

            if found_icon is not None:
                icon_val = self._validator.validate(found_icon.path, ThemeType.ICON)
                if not icon_val.valid:
                    warn_msg = "; ".join(icon_val.warnings) or "Icon pack is incomplete or invalid."
                    if force:
                        warnings.append(f"Icon theme '{icon_to_apply}' is incomplete: {warn_msg}")
                    else:
                        raise ThemeValidationError(
                            f"Icon theme '{icon_to_apply}' is invalid: {warn_msg}"
                        )
                elif icon_val.warnings:
                    warnings.extend(icon_val.warnings)

        # 3. Cursor Theme resolution & validation
        if cursor_to_apply is not None:
            found_cursor = self._scanner.find_theme(cursor_to_apply, ThemeType.CURSOR)
            if not found_cursor:
                if use_fallback:
                    fb_cursor = self._fallback_manager.resolve_fallback_for_component(
                        ThemeType.CURSOR
                    )
                    warnings.append(
                        f"Cursor theme '{cursor_to_apply}' not found; fallback in use: '{fb_cursor}'."
                    )
                    cursor_to_apply = fb_cursor
                    found_cursor = self._scanner.find_theme(fb_cursor, ThemeType.CURSOR)
                else:
                    raise ThemeNotFoundError(
                        f"Cursor theme '{cursor_to_apply}' was not found on the system."
                    )

            if found_cursor is not None:
                cursor_val = self._validator.validate(found_cursor.path, ThemeType.CURSOR)
                if not cursor_val.valid:
                    warn_msg = (
                        "; ".join(cursor_val.warnings) or "Cursor theme is incomplete or invalid."
                    )
                    if force:
                        warnings.append(
                            f"Cursor theme '{cursor_to_apply}' is incomplete: {warn_msg}"
                        )
                    else:
                        raise ThemeValidationError(
                            f"Cursor theme '{cursor_to_apply}' is invalid: {warn_msg}"
                        )
                elif cursor_val.warnings:
                    warnings.extend(cursor_val.warnings)

        # 4. Shell Theme resolution & validation
        found_shell: Theme | None = None
        if shell_to_apply is not None:
            found_shell = self._scanner.find_theme(shell_to_apply, ThemeType.SHELL)
            if not found_shell:
                if use_fallback:
                    fb_shell = self._fallback_manager.resolve_fallback_for_component(
                        ThemeType.SHELL
                    )
                    warnings.append(
                        f"GNOME Shell theme '{shell_to_apply}' not found; fallback in use: '{fb_shell}'."
                    )
                    shell_to_apply = fb_shell
                    found_shell = self._scanner.find_theme(fb_shell, ThemeType.SHELL)
                else:
                    raise ThemeNotFoundError(
                        f"GNOME Shell theme '{shell_to_apply}' was not found on the system."
                    )

            if found_shell is not None:
                shell_val = self._validator.validate(found_shell.path, ThemeType.SHELL)
                if not shell_val.valid:
                    warn_msg = (
                        "; ".join(shell_val.warnings) or "Shell theme is incomplete or invalid."
                    )
                    if force:
                        warnings.append(
                            f"GNOME Shell theme '{shell_to_apply}' is incomplete: {warn_msg}"
                        )
                    else:
                        raise ThemeValidationError(
                            f"GNOME Shell theme '{shell_to_apply}' is invalid: {warn_msg}"
                        )
                elif shell_val.warnings:
                    warnings.extend(shell_val.warnings)

        # 5. Color scheme validation
        if (
            theme_set.color_scheme is not None
            and theme_set.color_scheme not in GSETTINGS_COLOR_SCHEMES
        ):
            raise ValueError(
                f"Invalid color scheme '{theme_set.color_scheme}'. Allowed choices: {list(GSETTINGS_COLOR_SCHEMES)}"
            )

        # 6. Shell theme support check
        ext_enabled = bool(self._extensions and self._extensions.is_user_theme_enabled())
        if shell_to_apply is not None and not (client.is_shell_theme_supported or ext_enabled):
            warning_msg = (
                "Cannot apply GNOME Shell theme: the 'User Themes' extension "
                "(schema org.gnome.shell.extensions.user-theme) is not installed or active."
            )
            logger.warning(warning_msg)
            warnings.append(warning_msg)
            shell_to_apply = None

        target_set = ThemeSet(
            gtk_theme=gtk_to_apply,
            icon_theme=icon_to_apply,
            cursor_theme=cursor_to_apply,
            color_scheme=theme_set.color_scheme,
            shell_theme=shell_to_apply,
        )
        client.apply(target_set)

        # 7b. Font configuration
        fonts_applied = False
        if fonts is not None:
            try:
                fonts_applied = client.apply_fonts(fonts)
                if fonts_applied:
                    logger.info("Font configuration applied: %s", fonts)
            except Exception as err:
                warnings.append(f"Failed to apply font configuration: {err}")
                logger.warning("Font application failed: %s", err)

        # 8. GTK4 / Libadwaita override
        gtk4_applied = False
        if found_gtk is not None and apply_gtk4_override:
            gtk4_applied = self._gtk4_linker.apply_override(found_gtk.path)
            if gtk4_applied:
                logger.info("GTK4/Libadwaita override applied for '%s'", found_gtk.name)
            else:
                logger.debug("No GTK4/3 compatible CSS folder found in '%s'", found_gtk.name)

        # 9. Automatic propagation to sandboxes (Flatpak and Snap)
        propagation_result: PropagationResult | None = None
        if propagate_sandbox and (gtk_to_apply is not None or icon_to_apply is not None):
            propagation_result = self._sandbox.propagate_all(
                gtk_theme=gtk_to_apply,
                icon_theme=icon_to_apply,
            )
            if propagation_result.warnings:
                warnings.extend(propagation_result.warnings)

        return ApplyResult(
            gtk_theme=gtk_to_apply,
            gtk4_override_applied=gtk4_applied,
            icon_theme=icon_to_apply,
            cursor_theme=cursor_to_apply,
            shell_theme=shell_to_apply,
            color_scheme=theme_set.color_scheme,
            warnings=warnings,
            sandbox_propagation=propagation_result,
        )

    def apply_unified_theme(
        self,
        theme_name: str,
        color_scheme: str | None = None,
        apply_gtk4_override: bool = True,
        propagate_sandbox: bool = True,
        force: bool = False,
    ) -> ApplyResult:
        """Apply a unified global theme (matching name across GTK and Shell).

        Args:
            theme_name: Theme name to look for as GTK and Shell.
            color_scheme: Optional color scheme ('default', 'prefer-dark', 'prefer-light').
            apply_gtk4_override: If True, apply GTK4 override when available.
            propagate_sandbox: If True, propagate themes to Flatpak and Snap apps.
            force: If True, bypass ThemeValidationError and apply anyway.

        Returns:
            ApplyResult containing details of applied themes.

        Raises:
            ThemeNotFoundError: If theme exists neither as GTK nor as Shell.
        """
        has_gtk = bool(self._scanner.find_theme(theme_name, ThemeType.GTK))
        has_shell = bool(self._scanner.find_theme(theme_name, ThemeType.SHELL))

        if not has_gtk and not has_shell:
            raise ThemeNotFoundError(
                f"Theme '{theme_name}' was not found as GTK or GNOME Shell on the system."
            )

        theme_set = ThemeSet(
            gtk_theme=theme_name if has_gtk else None,
            shell_theme=theme_name if has_shell else None,
            color_scheme=color_scheme,
        )

        return self.apply_themes(
            theme_set,
            apply_gtk4_override=apply_gtk4_override,
            propagate_sandbox=propagate_sandbox,
            force=force,
        )

    def apply_component(
        self,
        component: ThemeType,
        theme_name: str,
        apply_gtk4_override: bool = True,
        propagate_sandbox: bool = True,
        force: bool = False,
    ) -> ApplyResult:
        """Apply a single theme component (GTK, icons, cursors, shell).

        Args:
            component: Theme category (ThemeType.GTK, ICON, CURSOR, SHELL).
            theme_name: Theme name to apply.
            apply_gtk4_override: If True, apply GTK4 override for GTK themes.
            propagate_sandbox: If True, propagate GTK themes and icon packs to Flatpak and Snap.
            force: If True, bypass ThemeValidationError and apply anyway.

        Returns:
            ApplyResult with application outcome.

        Raises:
            ThemeNotFoundError: If the specified theme does not exist on the system.
            GSettingsUnavailableError: If GSettings is unavailable.
        """
        found = self._scanner.find_theme(theme_name, component)
        if not found:
            raise ThemeNotFoundError(
                f"Theme '{theme_name}' for component '{component}' was not found."
            )

        kwargs = {}
        if component == ThemeType.GTK:
            kwargs["gtk_theme"] = theme_name
        elif component == ThemeType.ICON:
            kwargs["icon_theme"] = theme_name
        elif component == ThemeType.CURSOR:
            kwargs["cursor_theme"] = theme_name
        elif component == ThemeType.SHELL:
            kwargs["shell_theme"] = theme_name

        theme_set = ThemeSet(**kwargs)
        return self.apply_themes(
            theme_set,
            apply_gtk4_override=apply_gtk4_override,
            propagate_sandbox=propagate_sandbox,
            force=force,
        )

    def apply_preset(
        self,
        preset_name: str,
        apply_gtk4_override: bool = True,
        propagate_sandbox: bool = True,
    ) -> ApplyResult:
        """Load and apply a stored preset.

        Args:
            preset_name: Identifier name of saved preset.
            apply_gtk4_override: If True, apply GTK4 override for GTK theme in preset.
            propagate_sandbox: If True, propagate themes to Flatpak and Snap.

        Returns:
            ApplyResult with application outcome.

        Raises:
            FileNotFoundError: If preset does not exist.
            ThemeNotFoundError: If a theme in the preset is not installed.
        """
        theme_set = self._presets.load_preset(preset_name)
        logger.info("Applying preset '%s': %s", preset_name, theme_set)
        return self.apply_themes(
            theme_set,
            apply_gtk4_override=apply_gtk4_override,
            propagate_sandbox=propagate_sandbox,
        )

    # -------------------------------------------------------------------------
    # Preset / Profile Management
    # -------------------------------------------------------------------------

    def save_current_as_preset(self, name: str, overwrite: bool = False) -> Path:
        """Save current desktop themes state as a reusable preset.

        Args:
            name: Identifier name of the preset.
            overwrite: If True, overwrite existing preset with same name.

        Returns:
            Path of the created JSON file.

        Raises:
            FileExistsError: If preset already exists and overwrite=False.
        """
        current_set = self.get_current_themes()
        return self._presets.save_preset(name, current_set, overwrite=overwrite)

    def load_preset(self, name: str) -> ThemeSet:
        """Load a stored preset and return associated ThemeSet.

        Args:
            name: Preset name to load.

        Returns:
            Corresponding ThemeSet instance.

        Raises:
            ValueError: If preset name is invalid.
            FileNotFoundError: If preset does not exist.
        """
        return self._presets.load_preset(name)

    def list_presets(self) -> list[str]:
        """Return alphabetically sorted list of available preset names."""
        return self._presets.list_presets()

    def delete_preset(self, name: str) -> bool:
        """Delete an existing preset.

        Args:
            name: Preset name to remove.

        Returns:
            True if preset was removed.

        Raises:
            FileNotFoundError: If preset does not exist.
        """
        return self._presets.delete_preset(name)

    # -------------------------------------------------------------------------
    # Global Themes Management (Phase 1)
    # -------------------------------------------------------------------------

    def list_global_themes(self) -> list[GlobalTheme]:
        """List all available global themes (bundled and user-created).

        Returns:
            Alphabetically ordered list of GlobalTheme instances.
        """
        return self._global_themes.list_global_themes()

    def get_global_theme(self, theme_id: str) -> GlobalTheme | None:
        """Find a global theme by ID or name.

        Args:
            theme_id: Identifier or name of the global theme.

        Returns:
            GlobalTheme if found, None otherwise.
        """
        return self._global_themes.get_global_theme(theme_id)

    def apply_global_theme(
        self,
        theme_id: str,
        propagate_sandbox: bool = True,
    ) -> ApplyResult:
        """Apply all components of a global theme to the desktop.

        Args:
            theme_id: Identifier or name of the global theme to apply.
            propagate_sandbox: If True, propagate theme changes to sandbox runtimes.

        Returns:
            ApplyResult summarizing results and any warnings.

        Raises:
            ThemeNotFoundError: If the global theme ID is not found.
        """
        theme = self.get_global_theme(theme_id)
        if theme is None:
            raise ThemeNotFoundError(f"Global theme '{theme_id}' not found.")

        logger.info("Applying global theme: '%s' (%s)", theme.name, theme.id)
        return self.apply_themes(
            theme.components,
            propagate_sandbox=propagate_sandbox,
            fonts=theme.fonts,
        )

    def save_current_as_global_theme(
        self,
        name: str,
        description: str = "",
        overwrite: bool = False,
        icon_override: str | None = None,
    ) -> GlobalTheme:
        """Save active desktop configuration as a user-created Global Theme.

        Args:
            name: User-facing name for the theme.
            description: Optional summary description.
            overwrite: If True, replace existing user theme with same name.
            icon_override: Optional custom icon file path for the theme.

        Returns:
            Saved GlobalTheme instance.
        """
        current_themes = self.get_current_themes()
        current_fonts = None
        try:
            current_fonts = self.get_current_fonts()
        except GSettingsUnavailableError as err:
            logger.debug("Could not capture fonts for global theme: %s", err)
        return self._global_themes.save_global_theme(
            name=name,
            theme_set=current_themes,
            description=description,
            overwrite=overwrite,
            icon_override=icon_override,
            fonts=current_fonts,
        )

    def save_theme_composition(
        self,
        composition: ThemeComposition,
        overwrite: bool = False,
        icon_override: str | None = None,
    ) -> GlobalTheme:
        """Save a ThemeComposition as a user-composed Global Theme.

        Args:
            composition: ThemeComposition object containing component selections.
            overwrite: If True, replace existing user theme with same name.
            icon_override: Optional custom icon file path for the theme.

        Returns:
            Saved GlobalTheme instance.
        """
        return self._theme_mixer.mix_and_save(
            composition, overwrite=overwrite, icon_override=icon_override
        )

    def get_current_fonts(self) -> FontConfig:
        """Return the active system font configuration.

        Returns:
            FontConfig with current interface, document, monospace fonts and scaling.

        Raises:
            GSettingsUnavailableError: If GSettings is unavailable.
        """
        client = self._ensure_gsettings()
        return client.get_fonts()

    def apply_fonts(self, fonts: FontConfig) -> bool:
        """Apply a font configuration to the active desktop (FASE 4 Task 4.3).

        Args:
            fonts: FontConfig instance with the font values to apply.

        Returns:
            True if at least one font key was applied successfully.

        Raises:
            GSettingsUnavailableError: If GSettings is unavailable.
        """
        client = self._ensure_gsettings()
        return client.apply_fonts(fonts)

    def delete_global_theme(self, theme_id_or_name: str) -> bool:
        """Delete a user-created Global Theme.

        Args:
            theme_id_or_name: ID or name of the user global theme.

        Returns:
            True if deleted.
        """
        return self._global_themes.delete_global_theme(theme_id_or_name)

    def update_global_theme(
        self,
        theme_id: str,
        theme_set: ThemeSet,
        name: str | None = None,
        description: str | None = None,
        icon_override: str | None = None,
        fonts: FontConfig | None = None,
    ) -> GlobalTheme:
        """Update an existing user-created Global Theme in place.

        Args:
            theme_id: ID or name of the user global theme to update.
            theme_set: New component selections (ThemeSet).
            name: Optional new human-readable theme name.
            description: Optional new description (keeps existing when None).
            icon_override: Optional new custom icon path (keeps existing when None).
            fonts: Optional new FontConfig (keeps existing when None).

        Returns:
            Updated GlobalTheme instance.
        """
        return self._global_themes.update_global_theme(
            theme_id=theme_id,
            theme_set=theme_set,
            name=name,
            description=description,
            icon_override=icon_override,
            fonts=fonts,
        )

    # -------------------------------------------------------------------------
    # Terminal Palette (Task 4.4)
    # -------------------------------------------------------------------------

    def get_current_terminal_palette(
        self, profile_id: str | None = None, terminal_id: str | None = None
    ) -> TerminalPalette | None:
        """Read current terminal palette and preferences.

        Args:
            profile_id: Optional profile UUID.
            terminal_id: Optional terminal identifier (e.g. 'ptyxis', 'gnome-terminal').

        Returns:
            TerminalPalette if available, None otherwise.
        """
        from .terminal_palette import (
            detect_installed_terminal,
            read_current_alacritty_palette,
            read_current_gnome_terminal_palette,
            read_current_kitty_palette,
            read_current_ptyxis_palette,
        )

        tid = terminal_id
        if tid is None:
            term = detect_installed_terminal()
            if term is not None:
                tid = term.terminal_type

        if tid == "ptyxis":
            return read_current_ptyxis_palette(profile_id=profile_id)
        if tid == "alacritty":
            return read_current_alacritty_palette()
        if tid == "kitty":
            return read_current_kitty_palette()
        return read_current_gnome_terminal_palette(profile_id=profile_id)

    def get_derived_terminal_palette(self, theme_name: str | None = None) -> TerminalPalette:
        """Derive a 16-color ANSI terminal palette from active or specified GTK theme colors.

        Args:
            theme_name: Optional theme name (uses active GTK theme if None).

        Returns:
            TerminalPalette instance.
        """
        from .css_extractor import extract_theme_colors

        target_theme = theme_name or self.get_current_themes().gtk_theme
        colors = None
        if target_theme:
            theme_obj = self._scanner.find_theme(target_theme, ThemeType.GTK)
            if theme_obj:
                colors = extract_theme_colors(theme_obj.path)

        palette_name = f"{target_theme} Palette" if target_theme else "Desktop Theme Palette"
        return derive_terminal_palette_from_colors(colors, name=palette_name)

    def list_terminal_profiles(
        self, terminal_id: str | None = None
    ) -> list[TerminalProfileSummary]:
        """List terminal profiles for the detected or specified terminal emulator.

        Args:
            terminal_id: Optional terminal identifier (e.g. 'ptyxis', 'gnome-terminal').

        Returns:
            List of TerminalProfileSummary instances.
        """
        from .terminal_palette import (
            detect_installed_terminal,
            list_gnome_terminal_profiles,
            list_ptyxis_profiles,
        )

        tid = terminal_id
        if tid is None:
            term = detect_installed_terminal()
            if term is not None:
                tid = term.terminal_type

        if tid == "ptyxis":
            return list_ptyxis_profiles()
        if tid == "gnome-terminal":
            return list_gnome_terminal_profiles()
        return []

    def create_terminal_profile(
        self,
        name: str,
        palette: TerminalPalette | None = None,
        terminal_id: str | None = None,
    ) -> str | None:
        """Create a new terminal profile.

        Args:
            name: Visible name for the profile.
            palette: Optional initial palette/preferences.
            terminal_id: Optional terminal identifier.

        Returns:
            UUID of newly created profile, or None on failure.
        """
        from .terminal_palette import (
            create_gnome_terminal_profile,
            create_ptyxis_profile,
            detect_installed_terminal,
        )

        tid = terminal_id
        if tid is None:
            term = detect_installed_terminal()
            if term is not None:
                tid = term.terminal_type

        if tid == "ptyxis":
            return create_ptyxis_profile(name, palette=palette)
        if tid == "gnome-terminal":
            return create_gnome_terminal_profile(name, palette=palette)
        return None

    def delete_terminal_profile(self, profile_id: str, terminal_id: str | None = None) -> bool:
        """Delete an inactive terminal profile.

        Args:
            profile_id: UUID of the profile to remove.
            terminal_id: Optional terminal identifier.

        Returns:
            True if removed, False if profile is active/default or error occurred.
        """
        from .terminal_palette import (
            delete_gnome_terminal_profile,
            delete_ptyxis_profile,
            detect_installed_terminal,
        )

        tid = terminal_id
        if tid is None:
            term = detect_installed_terminal()
            if term is not None:
                tid = term.terminal_type

        if tid == "ptyxis":
            return delete_ptyxis_profile(profile_id)
        if tid == "gnome-terminal":
            return delete_gnome_terminal_profile(profile_id)
        return False

    def set_default_terminal_profile(self, profile_id: str, terminal_id: str | None = None) -> bool:
        """Set a terminal profile as the default.

        Args:
            profile_id: UUID of the profile to set as default.
            terminal_id: Optional terminal identifier.

        Returns:
            True if successful, False otherwise.
        """
        from .terminal_palette import (
            detect_installed_terminal,
            set_default_gnome_terminal_profile,
            set_default_ptyxis_profile,
        )

        tid = terminal_id
        if tid is None:
            term = detect_installed_terminal()
            if term is not None:
                tid = term.terminal_type

        if tid == "ptyxis":
            return set_default_ptyxis_profile(profile_id)
        if tid == "gnome-terminal":
            return set_default_gnome_terminal_profile(profile_id)
        return False

    def detect_os(self) -> Any:
        """Detect host Linux distribution, version, and default package manager."""
        from .os_detector import detect_os

        return detect_os()

    def get_install_command(self, dependency: str) -> str:
        """Return the distribution-specific installation command for a dependency.

        Args:
            dependency: Identifier or name of the dependency.

        Returns:
            Exact shell installation command for the detected host OS.
        """
        from .os_detector import get_install_command

        return get_install_command(dependency, os_info=self.detect_os())

    def get_os_install_commands(self, dependency: str) -> dict[str, str]:
        """Return installation commands for a dependency across major Linux distributions.

        Args:
            dependency: Identifier or name of the dependency.

        Returns:
            Dictionary mapping distribution names to their shell installation commands.
        """
        from .os_detector import get_os_install_commands

        return get_os_install_commands(dependency)

    def get_extension_manager_install_options(self) -> list[dict[str, str]]:
        """Return available installation options for Extension Manager across package systems.

        Returns:
            List of dictionaries with 'id', 'name', 'command', and 'description'.
        """
        from .os_detector import get_extension_manager_install_options

        return get_extension_manager_install_options(os_info=self.detect_os())

    def detect_terminal(self) -> Any:
        """Detect active terminal or default terminal emulator."""
        from .terminal_detector import detect_terminal

        return detect_terminal()

    def detect_default_terminal(self) -> Any:
        """Detect the system default terminal emulator."""
        from .terminal_detector import detect_default_terminal

        return detect_default_terminal()

    def get_terminal_profile(self, terminal_id: str | None = None) -> Any:
        """Retrieve the capability profile and commands for a given or detected terminal.

        Args:
            terminal_id: Optional terminal identifier. If None, uses detected terminal.

        Returns:
            TerminalProfile instance.
        """
        from .terminal_profile import get_terminal_profile

        if terminal_id is None:
            detected = self.detect_terminal()
            terminal_id = getattr(detected, "terminal_id", "unknown")

        os_info = self.detect_os()
        return get_terminal_profile(terminal_id=terminal_id, os_info=os_info)

    def apply_terminal_palette(
        self,
        palette: TerminalPalette,
        profile_id: str | None = None,
        terminal_id: str | None = None,
    ) -> bool:
        """Apply terminal palette to the detected or target terminal emulator.

        Args:
            palette: TerminalPalette to apply.
            profile_id: Optional profile UUID.
            terminal_id: Optional terminal identifier (e.g. 'ptyxis', 'gnome-terminal').

        Returns:
            True if applied successfully, False otherwise.
        """
        from .terminal_palette import (
            apply_palette_to_alacritty,
            apply_palette_to_gnome_console,
            apply_palette_to_gnome_terminal,
            apply_palette_to_kitty,
            apply_palette_to_ptyxis,
            detect_installed_terminal,
        )

        tid = terminal_id
        if tid is None:
            term = detect_installed_terminal()
            if term is not None:
                tid = term.terminal_type

        if tid == "ptyxis":
            return apply_palette_to_ptyxis(palette, profile_id=profile_id)
        if tid == "kgx":
            return apply_palette_to_gnome_console(palette)
        if tid == "gnome-terminal":
            return apply_palette_to_gnome_terminal(palette, profile_id=profile_id)
        if tid == "alacritty":
            return apply_palette_to_alacritty(palette)
        if tid == "kitty":
            return apply_palette_to_kitty(palette)
        logger.warning(
            "Terminal '%s' does not currently support automated palette application", tid
        )
        return False

    # -------------------------------------------------------------------------
    # Theme Installation and Uninstallation
    # -------------------------------------------------------------------------

    def inspect_theme_source(self, source_path: Path) -> list[tuple[str, ThemeType]]:
        """Inspect a local source (archive or directory) detecting themes and components.

        Does not modify the source and performs no installation.

        Args:
            source_path: Path to archive file or folder to analyze.

        Returns:
            List of tuples (theme_name, theme_type) for each identified component.

        Raises:
            FileNotFoundError: If source_path does not exist.
            ArchiveExtractionError: If archive is corrupted or unsupported.
            ThemeValidationError: If no valid theme structure is detected.
        """
        logger.info("Theme source inspection requested: %s", source_path)
        results = self._installer.inspect_source(source_path=Path(source_path))
        return [(name, t_type) for name, _, t_type in results]

    def install_theme_directory(
        self,
        directory_path: Path,
        theme_type: ThemeType | None = None,
        custom_name: str | None = None,
        overwrite: bool = False,
        target_dir: str | Path | None = None,
    ) -> list[Theme]:
        """Install themes from a local directory into user directories.

        Does not modify or delete the source directory.

        Args:
            directory_path: Path to theme directory.
            theme_type: Optional type filter.
            custom_name: Custom destination folder name.
            overwrite: If True, overwrite pre-existing folders.
            target_dir: Optional destination ('xdg', 'legacy', or custom Path).

        Returns:
            List of successfully installed Theme instances.
        """
        logger.info(
            "Theme directory installation requested: %s (target_dir=%s)", directory_path, target_dir
        )
        res = self._installer.install_directory(
            directory_path=Path(directory_path),
            theme_type=theme_type,
            custom_name=custom_name,
            overwrite=overwrite,
            target_dir=target_dir,
        )
        self._scanner.invalidate_cache()
        return res

    def install_theme_archive(
        self,
        archive_path: Path,
        theme_type: ThemeType | None = None,
        custom_name: str | None = None,
        overwrite: bool = False,
        target_dir: str | Path | None = None,
    ) -> list[Theme]:
        """Extract, validate, and install themes from a compressed archive (.zip, .tar.*).

        Args:
            archive_path: Path to archive file.
            theme_type: Optional type filter.
            custom_name: Custom destination folder name.
            overwrite: If True, overwrite pre-existing folders.
            target_dir: Optional destination ('xdg', 'legacy', or custom Path).

        Returns:
            List of successfully installed Theme instances.
        """
        logger.info(
            "Theme archive installation requested: %s (target_dir=%s)", archive_path, target_dir
        )
        res = self._installer.install(
            archive_path=Path(archive_path),
            theme_type=theme_type,
            custom_name=custom_name,
            overwrite=overwrite,
            target_dir=target_dir,
        )
        self._scanner.invalidate_cache()
        return res

    def install_theme(
        self,
        source_path: Path,
        theme_type: ThemeType | None = None,
        custom_name: str | None = None,
        overwrite: bool = False,
        target_dir: str | Path | None = None,
    ) -> list[Theme]:
        """Install one or more themes from a local source (directory or archive).

        Automatically recognizes directory vs archive.

        Args:
            source_path: Path to archive file or theme directory.
            theme_type: Optional type filter.
            custom_name: Custom destination folder name.
            overwrite: If True, overwrite pre-existing folders.
            target_dir: Optional destination ('xdg', 'legacy', or custom Path).

        Returns:
            List of successfully installed Theme instances.
        """
        logger.info(
            "Theme installation requested from source: %s (target_dir=%s)", source_path, target_dir
        )
        res = self._installer.install(
            archive_path=Path(source_path),
            theme_type=theme_type,
            custom_name=custom_name,
            overwrite=overwrite,
            target_dir=target_dir,
        )
        self._scanner.invalidate_cache()
        return res

    def uninstall_theme(self, name: str, theme_type: ThemeType) -> bool:
        """Uninstall a specific theme from user directories.

        Args:
            name: Theme directory name to uninstall.
            theme_type: Theme type.

        Returns:
            True if theme was uninstalled successfully.

        Raises:
            ThemeNotFoundError: If theme is not found in user directories.
        """
        logger.info("Theme uninstallation requested: '%s' (%s)", name, theme_type)
        res = self._installer.uninstall(theme_name=name, theme_type=theme_type)
        self._scanner.invalidate_cache()
        return res

    def apply_custom_theme_to_snap(
        self,
        theme_name: str,
        theme_path: Path | None = None,
        icon_name: str | None = None,
        icon_path: Path | None = None,
    ) -> dict[str, Any]:
        """Build and connect a custom Content Snap for a theme (including matching icons).

        Args:
            theme_name: Name of theme.
            theme_path: Optional explicit theme directory path.
            icon_name: Optional explicit icon/cursor theme name.
            icon_path: Optional explicit icon directory path.

        Returns:
            Dict containing results of the Content Snap build and connection.
        """
        from .theme_snap_manager import apply_custom_theme_with_snap_support

        if theme_path is None:
            found = self._scanner.find_theme(theme_name, ThemeType.GTK)
            if not found:
                raise ThemeNotFoundError(f"GTK theme '{theme_name}' not found on system.")
            target_path = found.path
        else:
            target_path = theme_path

        # Resolve icon path if not provided
        resolved_icon_name = icon_name
        resolved_icon_path = icon_path

        if resolved_icon_path is None:
            # 1. Try finding icons with the same theme name (e.g. Colloid)
            found_icon = self._scanner.find_theme(theme_name, ThemeType.ICON)
            if not found_icon:
                # 2. Try current active icon theme from GSettings
                try:
                    curr = self.get_current_themes()
                    if curr.icon_theme:
                        found_icon = self._scanner.find_theme(curr.icon_theme, ThemeType.ICON)
                except Exception:
                    pass

            if found_icon:
                resolved_icon_name = found_icon.name
                resolved_icon_path = found_icon.path

        return apply_custom_theme_with_snap_support(
            theme_name=theme_name,
            theme_path=target_path,
            icon_name=resolved_icon_name,
            icon_path=resolved_icon_path,
        )

    def search_store(
        self,
        query: str = "",
        category: str | StoreCategory | ThemeType | None = None,
        page: int = 0,
        page_size: int = 20,
        sort: str = "new",
    ) -> list[StoreItem]:
        """Search themes and icons on the online store (Pling / OpenDesktop).

        Args:
            query: Keyword search string.
            category: Filter by category (ThemeType, StoreCategory, or ID string).
            page: 0-indexed page number.
            page_size: Max results to return.
            sort: Sort criteria ("new", "rating", "high", etc.).

        Returns:
            List of StoreItem objects.
        """
        return self._store_client.search(
            query=query,
            category=category,
            page=page,
            page_size=page_size,
            sort=sort,
        )

    def get_store_item_details(self, item_id: str | int) -> StoreItem:
        """Fetch complete metadata and download files for an online store item.

        Args:
            item_id: Item identifier.

        Returns:
            StoreItem instance with full metadata.
        """
        return self._store_client.get_details(item_id=item_id)

    def download_store_item(
        self,
        item_id: str | int,
        dest_dir: Path | str,
        file_index: int = 1,
        file_name: str | None = None,
        progress_callback: Any = None,
    ) -> Path:
        """Download an item's archive file from the online store.

        Args:
            item_id: Item identifier.
            dest_dir: Destination directory.
            file_index: 1-indexed file number to download.
            file_name: Optional explicit filename.
            progress_callback: Optional callback(bytes_downloaded, total_bytes).

        Returns:
            Path of downloaded file.
        """
        return self._store_client.download(
            item_id=item_id,
            dest_dir=dest_dir,
            file_index=file_index,
            file_name=file_name,
            progress_callback=progress_callback,
        )

    def install_store_item(
        self,
        item_id: str | int,
        file_index: int = 1,
        overwrite: bool = False,
        target_dir: str | Path | None = None,
        progress_callback: Any = None,
    ) -> list[Theme]:
        """Download and install an online store item in one single operation.

        Downloads the archive to a temporary directory, then extracts, validates,
        and installs the discovered theme(s) into user theme directories.

        Args:
            item_id: Item identifier.
            file_index: 1-indexed file number to install.
            overwrite: If True, overwrite existing themes with same name.
            target_dir: Optional destination target ('xdg', 'legacy', or Path).
            progress_callback: Optional download progress callback.

        Returns:
            List of installed Theme instances.
        """
        import tempfile

        with tempfile.TemporaryDirectory() as tmp_download_dir:
            downloaded_archive = self.download_store_item(
                item_id=item_id,
                dest_dir=Path(tmp_download_dir),
                file_index=file_index,
                progress_callback=progress_callback,
            )
            return self.install_theme(
                source_path=downloaded_archive,
                overwrite=overwrite,
                target_dir=target_dir,
            )

    def integrate_desktop(
        self,
        custom_target_apps_dir: Path | None = None,
        custom_target_icons_dir: Path | None = None,
        custom_target_mime_dir: Path | None = None,
        custom_exec_path: str | None = None,
    ) -> bool:
        """Perform desktop integration installing .desktop, MIME type, and hicolor icons.

        Args:
            custom_target_apps_dir: Optional custom applications target directory.
            custom_target_icons_dir: Optional custom icons target directory.
            custom_target_mime_dir: Optional custom MIME target directory.
            custom_exec_path: Optional custom Exec= path in desktop entry.

        Returns:
            True if integration succeeded, False otherwise.
        """
        from .desktop_integration import integrate_desktop

        return integrate_desktop(
            custom_target_apps_dir=custom_target_apps_dir,
            custom_target_icons_dir=custom_target_icons_dir,
            custom_target_mime_dir=custom_target_mime_dir,
            custom_exec_path=custom_exec_path,
        )
