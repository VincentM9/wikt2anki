"""Qt dialog and background task runner for the wikt2anki Anki add-on."""

import threading

from aqt import mw
from aqt.qt import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QProgressDialog,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
)

from . import cards_compat, core


def _exec_dialog(dialog):
    runner = getattr(dialog, "exec", None)
    if runner is None:
        runner = dialog.exec_
    return runner()


def _existing_decks():
    if mw is None or mw.col is None:
        return []
    return sorted(mw.col.decks.all_names())


class WiktionaryCardsDialog(QDialog):
    """Collect word lookup options from the user."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Wiktionary cards")
        self.setMinimumWidth(420)
        self.request = None

        layout = QVBoxLayout(self)
        form = QFormLayout()

        self.lang_edit = QComboBox(self)
        self.lang_edit.setEditable(True)
        for code, name in sorted(cards_compat.LANGUAGE_NAMES.items()):
            self.lang_edit.addItem("{0} ({1})".format(code, name), code)
        self.lang_edit.setCurrentText("en")
        self.lang_edit.setToolTip("Language code (e.g. es, fr, ja) or English name (e.g. Spanish).")
        form.addRow("Word language:", self.lang_edit)

        self.deck_combo = QComboBox(self)
        self.deck_combo.setEditable(True)
        decks = _existing_decks()
        for name in decks:
            self.deck_combo.addItem(name)
        if core.DEFAULT_DECK in decks:
            self.deck_combo.setCurrentText(core.DEFAULT_DECK)
        else:
            self.deck_combo.setCurrentText(core.DEFAULT_DECK)
        form.addRow("Deck:", self.deck_combo)

        self.max_defs_spin = QSpinBox(self)
        self.max_defs_spin.setRange(core.MIN_MAX_DEFS, core.MAX_MAX_DEFS)
        self.max_defs_spin.setValue(core.DEFAULT_MAX_DEFS)
        form.addRow("Definitions per word:", self.max_defs_spin)

        self.examples_check = QCheckBox("Include example sentences", self)
        self.examples_check.setChecked(True)
        form.addRow("", self.examples_check)

        self.reverse_check = QCheckBox("Also make reverse cards (definition -> word)", self)
        self.reverse_check.setChecked(False)
        form.addRow("", self.reverse_check)

        layout.addLayout(form)

        layout.addWidget(QLabel("Words (one per line; # starts a comment):", self))
        self.words_edit = QPlainTextEdit(self)
        self.words_edit.setPlaceholderText("hola\ngracias\nserendipity")
        self.words_edit.setMinimumHeight(140)
        layout.addWidget(self.words_edit)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.ok_button = QPushButton("Create cards", self)
        self.ok_button.setDefault(True)
        self.cancel_button = QPushButton("Cancel", self)
        self.ok_button.clicked.connect(self._on_submit)
        self.cancel_button.clicked.connect(self.reject)
        buttons.addWidget(self.ok_button)
        buttons.addWidget(self.cancel_button)
        layout.addLayout(buttons)

    def _raw_language(self):
        text = self.lang_edit.currentText().strip()
        # Handle selecting a dropdown entry like "es (Spanish)".
        if "(" in text and text.endswith(")"):
            return text.split("(", 1)[0].strip()
        return text

    def _on_submit(self):
        try:
            self.request = core.validate_options(
                lang=self._raw_language(),
                words_text=self.words_edit.toPlainText(),
                deck=self.deck_combo.currentText(),
                max_defs=int(self.max_defs_spin.value()),
                include_examples=self.examples_check.isChecked(),
                reverse=self.reverse_check.isChecked(),
            )
        except ValueError as exc:
            QMessageBox.warning(self, "Wiktionary cards", str(exc))
            return
        self.accept()


def _run_lookup(request):
    """Run Wiktionary lookups in the background with a cancelable progress dialog."""
    cancel_event = threading.Event()
    total = len(request.words)

    progress = QProgressDialog("Starting Wiktionary lookups…", "Cancel", 0, total, mw)
    progress.setWindowTitle("Wiktionary cards")
    progress.setAutoClose(False)
    progress.setAutoReset(False)
    progress.setMinimumDuration(0)
    progress.setValue(0)
    closed = [False]

    def on_cancel():
        cancel_event.set()
        progress.setLabelText("Cancelling…")

    progress.canceled.connect(on_cancel)
    progress.show()

    def on_progress(index, count, word):
        def update():
            if closed[0] or cancel_event.is_set():
                return
            progress.setLabelText("Looking up {0}/{1}: {2}…".format(index, count, word))
            progress.setValue(index)

        mw.taskman.run_on_main(update)

    def task():
        return core.lookup_words(request, on_progress=on_progress, cancel_event=cancel_event)

    def on_done(future):
        closed[0] = True
        progress.close()
        try:
            outcome = future.result()
        except Exception as exc:
            QMessageBox.critical(mw, "Wiktionary cards", "Lookup failed:\n{0}".format(exc))
            return

        if outcome.cancelled:
            summary = core.format_summary(
                deck=request.deck, added=0, updated=0, not_found=[], cancelled=True
            )
            QMessageBox.information(mw, "Wiktionary cards", summary)
            return

        added = 0
        updated = 0
        if outcome.cards:
            try:
                result = core.apply_cards_to_collection(
                    mw.col, outcome.cards, request.deck, reverse=request.reverse
                )
            except Exception as exc:
                QMessageBox.critical(
                    mw, "Wiktionary cards", "Could not add cards to Anki:\n{0}".format(exc)
                )
                return
            added = result.added
            updated = result.updated
            mw.reset()

        summary = core.format_summary(
            deck=request.deck,
            added=added,
            updated=updated,
            not_found=outcome.not_found,
            errors=outcome.errors,
        )
        QMessageBox.information(mw, "Wiktionary cards", summary)

    mw.taskman.run_in_background(task, on_done)


def open_dialog():
    if mw is None or mw.col is None:
        return
    dialog = WiktionaryCardsDialog(mw)
    if _exec_dialog(dialog) and dialog.request is not None:
        _run_lookup(dialog.request)
