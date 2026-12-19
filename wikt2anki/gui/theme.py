"""GNOME 2 HIG (2.32) stylesheet and palette constants for NiceGUI / Quasar.

Colors come directly from the basic GNOME 32-color palette in
``hig-ch-layout.xml`` (Basic 3D neutrals, Blue accent, Accent Red/Yellow/Green,
White, and Black). Material/Quasar defaults (uppercase buttons, ripples,
elevation shadows, large corner radii, primary blue text, NiceGUI outer
padding/gaps) are explicitly neutralized.
"""

# Basic GNOME 32-color palette values used by the UI.
PALETTE = {
    "bg_window": "#EAE8E3",          # Basic 3D Hilight
    "bg_medium": "#BAB5AB",          # Basic 3D Medium
    "border_dark": "#807D74",        # Basic 3D Dark
    "border_shadow": "#565248",      # 3D Shadow
    "blue_hilight": "#9DB8D2",       # Blue Hilight
    "blue_medium": "#7590AE",        # Blue Medium
    "blue_dark": "#4B6983",          # Blue Dark
    "blue_shadow": "#314E6C",        # Blue Shadow
    "accent_red": "#DF421E",         # Accent Red
    "accent_red_dark": "#990000",    # Accent Red Dark
    "accent_yellow": "#EED680",      # Accent Yellow
    "accent_yellow_dark": "#D1940C", # Accent Yellow Dark
    "accent_green": "#46A046",       # Accent Green
    "accent_green_dark": "#267726",  # Accent Green Dark
    "white": "#FFFFFF",              # White
    "black": "#000000",              # Black
}

GNOME2_CSS = """\
:root {
  --g2-bg: #EAE8E3;
  --g2-bg-light: #F3F1ED;
  --g2-bg-pressed: #D6D3CB;
  --g2-medium: #BAB5AB;
  --g2-dark: #807D74;
  --g2-shadow: #565248;
  --g2-blue-hi: #9DB8D2;
  --g2-blue: #7590AE;
  --g2-blue-dark: #4B6983;
  --g2-blue-shadow: #314E6C;
  --g2-red: #DF421E;
  --g2-red-dark: #990000;
  --g2-yellow: #EED680;
  --g2-yellow-dark: #D1940C;
  --g2-green: #46A046;
  --g2-green-dark: #267726;
  --g2-white: #FFFFFF;
  --g2-black: #000000;
  --q-primary: #4B6983;
  --q-secondary: #7590AE;
  --q-accent: #314E6C;
  --q-negative: #DF421E;
  --q-warning: #D1940C;
  --q-positive: #46A046;
  --q-info: #4B6983;
  --nicegui-default-padding: 0px;
  --nicegui-default-gap: 0px;
}

*, *::before, *::after {
  box-sizing: border-box;
}

html, body {
  width: 100%;
  height: 100%;
  margin: 0 !important;
  padding: 0 !important;
  overflow: hidden !important;
  background-color: var(--g2-bg) !important;
  color: var(--g2-black) !important;
  font-family: "Sans", "DejaVu Sans", "Liberation Sans", "Noto Sans", "Segoe UI", Arial, sans-serif !important;
  font-size: 13px !important;
  line-height: 1.35 !important;
}

#app,
#q-app,
.q-layout,
.q-page-container,
.q-page,
.nicegui-content {
  background-color: var(--g2-bg) !important;
  color: var(--g2-black) !important;
  margin: 0 !important;
  padding: 0 !important;
  gap: 0 !important;
  width: 100% !important;
  height: 100vh !important;
  min-height: 0 !important;
  max-height: 100vh !important;
  overflow: hidden !important;
  display: flex !important;
  flex-direction: column !important;
  align-items: stretch !important;
}

/* Strip Material ripples and elevation shadows globally */
.q-ripple, .q-focus-helper {
  display: none !important;
}
.q-card, .q-btn, .q-menu, .q-dialog__inner > div, .q-table__container,
.q-field__control, .shadow-1, .shadow-2, .shadow-3, .shadow-4, .shadow-5 {
  box-shadow: none !important;
}
.q-btn, .q-tab, .q-item, .q-chip, .q-badge {
  text-transform: none !important;
  letter-spacing: normal !important;
}

/* App shell fills the exact viewport with zero page scrollbars */
.g2-shell {
  display: flex;
  flex-direction: column;
  width: 100%;
  height: 100vh;
  min-width: 0;
  min-height: 0;
  overflow: hidden;
  background: var(--g2-bg);
}

/* Menubar: black text on window background, selection blue + white text on hover/open */
.g2-menubar {
  flex: 0 0 auto;
  display: flex;
  align-items: center;
  gap: 2px;
  background: var(--g2-bg);
  border-bottom: 1px solid var(--g2-medium);
  padding: 2px 6px;
  min-height: 26px;
  user-select: none;
}
.g2-menu-btn.q-btn {
  min-height: 22px !important;
  padding: 1px 8px !important;
  border-radius: 2px !important;
  background: transparent !important;
  color: var(--g2-black) !important;
  font-size: 13px !important;
  font-weight: 400 !important;
  border: 1px solid transparent !important;
}
.g2-menu-btn.q-btn .q-btn__content,
.g2-menu-btn.q-btn .block,
.g2-menu-btn.q-btn span {
  color: var(--g2-black) !important;
}
.g2-menu-btn.q-btn:hover,
.g2-menu-btn.q-btn:focus-visible,
.g2-menu-btn.q-btn[aria-expanded="true"] {
  background: var(--g2-blue-dark) !important;
  color: var(--g2-white) !important;
  border-color: var(--g2-blue-shadow) !important;
}
.g2-menu-btn.q-btn:hover .q-btn__content,
.g2-menu-btn.q-btn:hover .block,
.g2-menu-btn.q-btn:hover span,
.g2-menu-btn.q-btn:focus-visible .q-btn__content,
.g2-menu-btn.q-btn:focus-visible .block,
.g2-menu-btn.q-btn:focus-visible span,
.g2-menu-btn.q-btn[aria-expanded="true"] .q-btn__content,
.g2-menu-btn.q-btn[aria-expanded="true"] .block,
.g2-menu-btn.q-btn[aria-expanded="true"] span {
  color: var(--g2-white) !important;
}

.g2-menu-popup {
  background: var(--g2-bg-light) !important;
  border: 1px solid var(--g2-dark) !important;
  border-radius: 0 !important;
  padding: 2px 0 !important;
  min-width: 220px !important;
  max-width: 360px !important;
  overflow: hidden !important;
  color: var(--g2-black) !important;
}
.g2-menu-popup .q-list {
  padding: 0 !important;
}
.g2-menu-popup .q-item {
  min-height: 24px !important;
  padding: 3px 12px !important;
  font-size: 13px !important;
  color: var(--g2-black) !important;
  border-radius: 0 !important;
  white-space: nowrap !important;
}
.g2-menu-row {
  display: flex;
  flex-direction: row;
  align-items: center;
  justify-content: space-between;
  width: 100%;
  gap: 24px;
  white-space: nowrap;
}
.g2-menu-left {
  display: flex;
  flex-direction: row;
  align-items: center;
  gap: 0;
}
.g2-menu-popup .q-item:hover:not(.disabled):not([aria-disabled="true"]) {
  background: var(--g2-blue-dark) !important;
  color: var(--g2-white) !important;
}
.g2-menu-popup .q-item:hover:not(.disabled):not([aria-disabled="true"]) .q-label,
.g2-menu-popup .q-item:hover:not(.disabled):not([aria-disabled="true"]) span,
.g2-menu-popup .q-item:hover:not(.disabled):not([aria-disabled="true"]) div {
  color: var(--g2-white) !important;
}
.g2-menu-popup .q-item.disabled,
.g2-menu-popup .q-item[aria-disabled="true"] {
  color: var(--g2-dark) !important;
  opacity: 0.65 !important;
  cursor: default !important;
}
.g2-menu-shortcut {
  color: var(--g2-shadow);
  font-size: 12px;
  margin-left: 0;
}
.g2-menu-sep {
  background: var(--g2-medium) !important;
  margin: 2px 6px !important;
}
.g2-menu-check {
  width: 16px;
  display: inline-block;
  text-align: center;
  margin-right: 6px;
  font-weight: 700;
}

/* Toolbar: 24px icons with black labels below; greyed icon + label when disabled */
.g2-toolbar {
  flex: 0 0 auto;
  display: flex;
  align-items: stretch;
  gap: 6px;
  background: var(--g2-bg);
  border-top: 1px solid var(--g2-white);
  border-bottom: 1px solid var(--g2-dark);
  padding: 4px 6px;
  overflow-x: auto;
  overflow-y: hidden;
}
.g2-tb-btn.q-btn {
  flex: 0 0 auto;
  min-width: 58px !important;
  padding: 4px 8px !important;
  border-radius: 2px !important;
  background: transparent !important;
  border: 1px solid transparent !important;
  color: var(--g2-black) !important;
  font-size: 12px !important;
  font-weight: 400 !important;
  line-height: 1.15 !important;
}
.g2-tb-btn.q-btn .g2-tb-label,
.g2-tb-btn.q-btn .q-btn__content {
  color: var(--g2-black) !important;
}
.g2-tb-icon {
  font-size: 24px !important;
  line-height: 24px !important;
}
.g2-tb-btn.q-btn:hover:not(.disabled):not([disabled]) {
  background: var(--g2-bg-light) !important;
  border-color: var(--g2-dark) !important;
  border-top-color: var(--g2-white) !important;
  border-left-color: var(--g2-white) !important;
}
.g2-tb-btn.q-btn:active:not(.disabled):not([disabled]) {
  background: var(--g2-bg-pressed) !important;
  border-color: var(--g2-dark) !important;
}
.g2-tb-btn.q-btn.disabled,
.g2-tb-btn.q-btn[disabled],
.g2-tb-btn.q-btn[aria-disabled="true"] {
  opacity: 0.5 !important;
  filter: grayscale(100%) !important;
  cursor: default !important;
}
.g2-tb-btn.q-btn.disabled .g2-tb-label,
.g2-tb-btn.q-btn.disabled .g2-tb-icon,
.g2-tb-btn.q-btn.disabled .q-btn__content,
.g2-tb-btn.q-btn[disabled] .g2-tb-label,
.g2-tb-btn.q-btn[disabled] .g2-tb-icon,
.g2-tb-btn.q-btn[disabled] .q-btn__content {
  color: var(--g2-dark) !important;
}
.g2-tb-sep {
  flex: 0 0 1px;
  width: 1px;
  background: var(--g2-medium);
  margin: 4px 2px;
}

/* Standard GNOME 2 buttons (12px horizontal padding, bevelled-but-flat, black text) */
.g2-btn.q-btn,
.g2-btn-default.q-btn {
  flex: 0 0 auto;
  min-height: 28px !important;
  padding: 2px 12px !important;
  border-radius: 2px !important;
  background: linear-gradient(to bottom, #F5F3EF, #E3DFD8) !important;
  color: var(--g2-black) !important;
  border: 1px solid var(--g2-dark) !important;
  border-top-color: var(--g2-medium) !important;
  border-left-color: var(--g2-medium) !important;
  font-size: 13px !important;
  font-weight: 400 !important;
}
.g2-btn.q-btn .q-btn__content,
.g2-btn-default.q-btn .q-btn__content {
  color: var(--g2-black) !important;
}
.g2-btn.q-btn:hover:not(.disabled):not([disabled]),
.g2-btn-default.q-btn:hover:not(.disabled):not([disabled]) {
  background: linear-gradient(to bottom, #FAF9F6, #EAE8E3) !important;
}
.g2-btn.q-btn:active:not(.disabled):not([disabled]),
.g2-btn-default.q-btn:active:not(.disabled):not([disabled]) {
  background: var(--g2-bg-pressed) !important;
}
.g2-btn-default.q-btn {
  border: 2px solid var(--g2-blue-shadow) !important;
  font-weight: 600 !important;
}
.g2-btn.q-btn.disabled,
.g2-btn-default.q-btn.disabled,
.g2-btn.q-btn[disabled],
.g2-btn-default.q-btn[disabled] {
  background: var(--g2-bg) !important;
  color: var(--g2-dark) !important;
  border-color: var(--g2-medium) !important;
  opacity: 0.75 !important;
}
.g2-btn.q-btn.disabled .q-btn__content,
.g2-btn-default.q-btn.disabled .q-btn__content,
.g2-btn.q-btn[disabled] .q-btn__content,
.g2-btn-default.q-btn[disabled] .q-btn__content {
  color: var(--g2-dark) !important;
}

/* Main workspace: 12px window padding, 12px pane spacing, fills remaining height */
.g2-workspace {
  flex: 1 1 0;
  min-height: 0;
  min-width: 0;
  display: flex;
  flex-direction: row;
  gap: 12px;
  padding: 12px;
  overflow: hidden;
  background: var(--g2-bg);
}
.g2-pane-left {
  flex: 0 0 300px;
  min-width: 180px;
  max-width: 38%;
  display: flex;
  flex-direction: column;
  gap: 6px;
  min-height: 0;
  overflow: hidden;
}
.g2-pane-right {
  flex: 1 1 0;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 12px;
  min-height: 0;
  overflow: hidden;
}
.g2-preview-section {
  flex: 1 1 52%;
  min-height: 0;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 6px;
  overflow: hidden;
}
.g2-chat-section {
  flex: 1 1 48%;
  min-height: 0;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 6px;
  overflow: hidden;
}
.g2-section-label {
  flex: 0 0 auto;
  font-weight: 700;
  font-size: 13px;
  color: var(--g2-black);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

/* Recessed white data boxes (deck list, preview iframe, transcript) */
.g2-well {
  background: var(--g2-white);
  border: 1px solid var(--g2-dark);
  border-right-color: var(--g2-medium);
  border-bottom-color: var(--g2-medium);
  border-radius: 1px;
  overflow: hidden;
  min-width: 0;
  min-height: 0;
}
.g2-deck-well {
  flex: 1 1 0;
  min-height: 0;
  overflow: auto;
}
.g2-preview-well {
  flex: 1 1 0;
  min-height: 0;
  overflow: hidden;
}

/* Deck table */
.g2-deck-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 13px;
}
.g2-deck-table th {
  text-align: left;
  font-weight: 600;
  background: linear-gradient(to bottom, #F3F1ED, #E2DFD9);
  border-bottom: 1px solid var(--g2-dark);
  border-right: 1px solid var(--g2-medium);
  padding: 4px 8px;
  position: sticky;
  top: 0;
  z-index: 1;
  color: var(--g2-black);
}
.g2-deck-table td {
  padding: 4px 8px;
  border-bottom: 1px solid #EFECE7;
  cursor: pointer;
  color: var(--g2-black);
}
.g2-deck-table tr.g2-selected td {
  background: var(--g2-blue-dark) !important;
  color: var(--g2-white) !important;
}
.g2-deck-table tr:hover:not(.g2-selected) td {
  background: #F4F6F9;
}

/* Preview iframe */
.g2-preview-frame {
  width: 100%;
  height: 100%;
  border: 0;
  background: var(--g2-white);
  display: block;
}

/* Conversation transcript */
.g2-messages {
  flex: 1 1 0;
  min-height: 0;
  min-width: 0;
  overflow-y: auto;
  overflow-x: hidden;
  padding: 8px 12px;
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.g2-entry-row {
  flex: 0 0 auto;
  display: flex;
  flex-direction: row;
  align-items: center;
  gap: 6px;
  width: 100%;
  min-width: 0;
}
.g2-entry-input {
  flex: 1 1 0;
  min-width: 0;
}
.g2-msg {
  padding: 4px 8px;
  border-radius: 1px;
  white-space: pre-wrap;
  word-break: break-word;
  user-select: text;
  font-size: 13px;
  color: var(--g2-black);
}
.g2-msg-user {
  background: #EDF2F7;
  border-left: 3px solid var(--g2-blue-dark);
}
.g2-msg-assistant {
  background: #FFFFFF;
  border-left: 3px solid var(--g2-green);
}
.g2-msg-output {
  background: #F8F7F4;
  border-left: 3px solid var(--g2-medium);
  font-family: "Monospace", "DejaVu Sans Mono", "Liberation Mono", monospace;
  font-size: 12px;
}
.g2-msg-info {
  color: var(--g2-shadow);
  font-style: italic;
}
.g2-msg-error {
  background: #FDF2EF;
  border-left: 3px solid var(--g2-red);
  color: var(--g2-red-dark);
}

/* Text inputs / selects */
.g2-input {
  min-width: 0 !important;
  width: 100%;
}
.g2-input .q-field__control {
  background: var(--g2-white) !important;
  border: 1px solid var(--g2-dark) !important;
  border-radius: 1px !important;
  min-height: 28px !important;
  height: 28px !important;
  padding: 0 6px !important;
}
.g2-input .q-field__control::before,
.g2-input .q-field__control::after {
  display: none !important;
}
.g2-input .q-field__native,
.g2-input .q-field__input {
  min-height: 26px !important;
  padding: 2px 0 !important;
  font-size: 13px !important;
  color: var(--g2-black) !important;
}
.g2-input .q-field__append,
.g2-input .q-field__marginal {
  height: 26px !important;
}
.g2-input .q-field__bottom {
  display: none !important;
}

/* Checkboxes and radios: 6px gap, black text, restrained GNOME blue accent */
.q-checkbox__label,
.q-radio__label {
  color: var(--g2-black) !important;
  font-size: 13px !important;
  padding-left: 6px !important;
}
.q-checkbox__inner--truthy,
.q-radio__inner--truthy {
  color: var(--g2-blue-dark) !important;
}

/* Busy cursor (HIG feedback: busy-interactive while background work runs) */
body.g2-busy {
  cursor: progress !important;
}

/* Statusbar (flat panels along bottom edge, always visible) */
.g2-statusbar {
  flex: 0 0 auto;
  display: flex;
  align-items: center;
  gap: 6px;
  background: var(--g2-bg);
  border-top: 1px solid var(--g2-medium);
  padding: 2px 6px;
  min-height: 24px;
  font-size: 12px;
  color: var(--g2-black);
  overflow: hidden;
}
.g2-status-panel {
  flex: 0 0 auto;
  padding: 1px 8px;
  border-left: 1px solid var(--g2-medium);
  white-space: nowrap;
}
.g2-status-panel:first-child {
  border-left: none;
}
.g2-status-activity {
  margin-left: auto;
  border-left: none;
}

/* Dialogs and Alerts (12px outer padding, 18px group spacing, 6px button gap, right-aligned buttons) */
.g2-dialog-card,
.g2-dialog-card.q-card,
.g2-dialog-card.nicegui-card {
  display: flex !important;
  flex-direction: column !important;
  align-items: stretch !important;
  gap: 0 !important;
  padding: 0 !important;
  background: var(--g2-bg) !important;
  border: 1px solid var(--g2-shadow) !important;
  border-radius: 2px !important;
  min-width: 380px;
  max-width: min(620px, calc(100vw - 24px));
  color: var(--g2-black) !important;
  overflow: hidden !important;
}
.g2-dialog-titlebar {
  width: 100%;
  background: linear-gradient(to bottom, #6D87A0, #4B6983);
  color: var(--g2-white);
  font-weight: 700;
  font-size: 13px;
  padding: 5px 12px;
  border-bottom: 1px solid var(--g2-blue-shadow);
}
.g2-dialog-body {
  width: 100%;
  padding: 12px;
  display: flex;
  flex-direction: column;
  align-items: stretch;
  gap: 12px;
}
.g2-form-row {
  width: 100%;
  display: grid;
  grid-template-columns: 110px 1fr;
  align-items: center;
  column-gap: 12px;
}
.g2-form-label {
  text-align: left;
  color: var(--g2-black);
  font-size: 13px;
}
.g2-group-header {
  font-weight: 700;
  font-size: 13px;
  color: var(--g2-black);
  margin-bottom: 6px;
}
.g2-group-indent {
  width: 100%;
  padding-left: 12px;
  display: flex;
  flex-direction: column;
  align-items: stretch;
  gap: 6px;
}
.g2-dialog-buttons {
  width: 100%;
  display: flex;
  flex-direction: row;
  justify-content: flex-end;
  align-items: center;
  gap: 6px;
  padding: 0 12px 12px 12px;
}
.g2-alert-row {
  width: 100%;
  display: flex;
  flex-direction: row;
  align-items: flex-start;
  gap: 12px;
  padding: 12px 12px 0 12px;
}
.g2-alert-text {
  display: flex;
  flex-direction: column;
  gap: 12px;
  min-width: 0;
  flex: 1 1 auto;
}
.g2-alert-primary {
  font-weight: 700;
  font-size: 15px;
  color: var(--g2-black);
  user-select: text;
  margin: 0;
}
.g2-alert-secondary {
  font-size: 13px;
  color: var(--g2-black);
  user-select: text;
  line-height: 1.4;
  margin: 0;
}
.g2-alert-buttons {
  width: 100%;
  display: flex;
  flex-direction: row;
  justify-content: flex-end;
  align-items: center;
  gap: 6px;
  padding: 24px 12px 12px 12px;
}

/* Single-client displaced alert wrapper */
.g2-blocked-wrap {
  width: 100%;
  height: 100vh;
  display: flex;
  align-items: center;
  justify-content: center;
  overflow: hidden;
  background: var(--g2-bg);
}
"""
