# 📌 TODO & Task Prioritari

Elenco delle feature e miglioramenti urgenti da implementare nelle prossime iterazioni.

---

## 🚨 Da Fare Assolutamente (Alta Priorità - Fase 6 / Backlog Immediato)

### 1. Sezione "Info / Informazioni sull'applicazione" (About Dialog / View)
- **Descrizione**: Aggiungere una finestra/dialog modale nativa Libadwaita (`Adw.AboutDialog` o `Adw.AboutWindow`) accessibile dal menu principale (hamburger menu o pulsante dedicato nella barra del titolo / barra laterale).
- **Contenuti e requisiti**:
  - **Nome applicazione**: GNOME Theme Manager
  - **Versione corrente**: dinamica, letta da `gnome_theme_manager.__version__` (es. `1.5.4`)
  - **Identificativo applicazione**: `io.github.granafilo.ThemeManager`
  - **Descrizione**: Manager modulare nativo per temi GTK, icone, cursori e GNOME Shell
  - **Ambiente runtime / Sandbox**: indicatore se l'app gira in Flatpak sandbox, Snap o nativa sul sistema host, con visualizzazione della versione GNOME corrente rilevata
  - **Link utili**:
    - Repository GitHub: `https://github.com/granafilo/GnomeThemeManager`
    - Segnalazione problemi / Issue tracker: `https://github.com/granafilo/GnomeThemeManager/issues`
    - Donazioni / Supporto o documentazione
  - **Licenza e Crediti**: Licenza GPL-3.0-or-later, sviluppatore e contributori
  - **i18n**: Tutte le stringhe localizzate tramite gettext (`po/en.po`, `po/it.po`).
