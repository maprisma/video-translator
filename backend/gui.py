"""Maprisma Video Translator caption controller: captions with adjustable expiry, provider settings and the
worker. Its Qt window stays hidden on COSMIC, where the caption helper draws the captions on an
overlay layer and the panel applet and the Maprisma Video Translator window show the controls."""
import collections
import fcntl
import json
import os
import re
from pathlib import Path
import signal
import stat
import sys
import time

from PySide6.QtCore import QEvent, QProcess, QTimer, Qt
from PySide6.QtGui import QFont, QFontMetrics, QPalette, QColor, QPainter, QPen
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox,
    QFormLayout, QHBoxLayout, QLabel, QLineEdit, QMainWindow, QScrollArea,
    QPushButton, QSpinBox, QTabWidget, QTextEdit, QVBoxLayout, QWidget)

from core import (CONFIG, LANGUAGES, destination_hint, endpoint_destination, load_tokens, peer_fd_is_me, MAX_CAPTION_CHARS, ACCENTS, HEX_COLOR, auto_bright, caption_colors, clean_model_ids, load_settings, read_theme,
                  save_json, text_color_options, valid_text_color)
import runtime_check

# The installed code this controller was started with: a controller left running through an
# app update never starts a worker (runtime_check.changed_since).
STARTED_CODE = runtime_check.code_fingerprint()

# The worker runs in its own transient systemd scope (cgroup): ffmpeg, a model download and
# an owned `ollama serve` belong to it whatever they do to their process group, and
# `systemctl --user stop` of the scope ends and waits for all of them.
STOP_GRACE_MS = 20000       # Stop/Close: time for the worker to release models and services itself
SCOPE_STOP_TIMEOUT = '5s'   # then the scope is stopped: TERM to every process, KILL after 5 s
START_DEADLINE_MS = (3600 + 600) * 1000   # download (1 h) + model load and provider
PROVIDER_DEADLINE_MS = 180 * 1000          # Refresh models / Auto-select (service start + requests)
OWNED_SERVICES = ('llama-server.service', 'ollama.service')
# Stops the given units and succeeds only once systemd itself reports each of them
# inactive or failed; an unreachable service manager or any other state counts as not done.
END_UNITS = ('systemctl --user stop -- "$@" 2>/dev/null; '
             'for unit; do state=$(systemctl --user is-active -- "$unit" 2>/dev/null); '
             'case "$state" in inactive|failed) ;; *) exit 1 ;; esac; done; exit 0')
CLEANUP_DEADLINE_MS = 90000   # one stop-and-confirm attempt
CLEANUP_ATTEMPTS = 5


class ResizeGrip(QWidget):
    """Always visible grip using compositor-native resizing on Wayland."""
    def __init__(self, parent):
        super().__init__(parent)
        self.setFixedSize(28, 28)
        self.setCursor(Qt.SizeFDiagCursor)
        self.setToolTip('Drag to resize captions')

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setPen(QPen(self.palette().color(QPalette.WindowText), 2))
        for offset in (7, 13, 19):
            painter.drawLine(26 - offset, 24, 24, 26 - offset)

    def mousePressEvent(self, event):
        handle = self.window().windowHandle()
        if event.button() == Qt.LeftButton and handle is not None:
            if handle.startSystemResize(Qt.RightEdge | Qt.BottomEdge):
                event.accept()
                return
        super().mousePressEvent(event)


MAX_STATUS_CHARS = 500
MAX_OVERLAY_TEXT = 32 * 1024  # characters of caption history sent to the shell's caption window
OVERLAY_TIMEOUT = 10  # seconds without a poll from the shell before the caption window counts as gone


class Window(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle('Maprisma Video Translator — Live captions')
        self.border_focused = True
        # COSMIC: the caption helper draws the captions and polls overlay-state; the Qt window is never shown.
        self.layer_mode = True
        self.layer_open = False
        self.overlay_seen = 0.0
        self.held_until = 0.0  # the settings window keeps the controller while it is open
        self.accent = 'blue'
        self.resize(900, 460)
        self.setMinimumSize(430, 124)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.settings = load_settings()
        self.resize(int(self.settings.get('width', 900)), int(self.settings.get('height', 460)))
        self.closing = False
        self.running = False
        self.starting = False
        self.downloading = False
        self.download_progress = None
        self.stopping = False
        self.last_error = ''
        self.models = []
        self.checks = []
        self.buffer = bytearray()
        self.caption_entries = []
        self.caption_received = False
        self.process = QProcess(self)
        self.process.setProcessChannelMode(QProcess.SeparateChannels)
        self.process.readyReadStandardOutput.connect(self.read_events)
        self.process.readyReadStandardError.connect(lambda: self.process.readAllStandardError())
        self.process.finished.connect(self.finished)
        self.process.errorOccurred.connect(self.worker_error)
        self.worker_scope = None
        self.owned_services = []  # provider services the worker started, until confirmed stopped
        self.forced_stop = False
        self.updated = False   # a worker action was refused: the app was updated under this controller
        self.deadline = QTimer(self)
        self.deadline.setSingleShot(True)
        self.deadline.timeout.connect(self.deadline_passed)
        self.boundary = QTimer(self)
        self.boundary.setSingleShot(True)
        self.boundary.timeout.connect(self.force_stop)
        # Ends the worker's scope and the provider service it started; a new worker (or
        # quitting) waits until this has confirmed that nothing of the old one is left.
        self.cleanup = QProcess(self)
        self.cleanup.finished.connect(self.cleanup_finished)
        self.cleanup_attempts = 0
        self.cleanup_timer = QTimer(self)
        self.cleanup_timer.setSingleShot(True)
        self.cleanup_timer.timeout.connect(lambda: self.cleanup.kill() if self.cleanup.state() != QProcess.NotRunning else None)
        self.provider_requests = collections.deque()  # start times of pending provider requests
        layout = QVBoxLayout()
        wrapper = QWidget()
        wrapper.setObjectName('videoTransSurface')
        wrapper.setLayout(layout)
        self.setCentralWidget(wrapper)
        buttons = QHBoxLayout()
        self.start = QPushButton('Start')
        self.start.clicked.connect(self.start_capture)
        self.stop = QPushButton('Stop / free models')
        self.stop.clicked.connect(self.stop_capture)
        self.stop.setEnabled(False)
        self.compact = QPushButton('Caption mode')
        self.compact.clicked.connect(self.toggle_compact)
        clear = QPushButton('Clear')
        clear.clicked.connect(self.clear_captions)
        self.scroll = QCheckBox('Follow new text')
        self.auto_bright = False
        self.overlay_timer = QTimer(self)
        self.overlay_timer.timeout.connect(self.watch_overlay)
        self.overlay_timer.start(2000)
        self.text_color = QComboBox()
        self.set_text_color(self.settings.get('text_color') if valid_text_color(self.settings.get('text_color')) else 'auto')
        self.scroll.setChecked(self.settings['auto_scroll'])
        for item in (self.start, self.stop, self.compact, clear, self.scroll):
            buttons.addWidget(item)
        # Translation controls belong to the panel menu and the Maprisma Video Translator window; this
        # hidden window only holds the state they show.
        self.start.hide()
        self.stop.hide()
        self.compact.hide()
        clear.hide()
        self.scroll.hide()
        self.tabs = QTabWidget()
        layout.addWidget(self.tabs)
        self.resize_grip = ResizeGrip(wrapper)
        layout.addWidget(self.resize_grip, 0, Qt.AlignRight)
        self.captions = QTextEdit()
        self.captions.setObjectName('videoTransCaptions')
        self.captions.setReadOnly(True)
        self.captions.document().setMaximumBlockCount(int(self.settings['history_lines']))
        self.tabs.addTab(self.captions, 'Captions')
        self.settings_widget = QWidget()
        self.form = QFormLayout(self.settings_widget)
        settings_scroll = QScrollArea()
        settings_scroll.setWidgetResizable(True)
        settings_scroll.setWidget(self.settings_widget)
        self.tabs.addTab(settings_scroll, 'Settings')
        self.tabs.setTabVisible(1, False)
        self.tabs.tabBar().hide()
        self.speech_provider = QComboBox()
        self.speech_provider.addItems(['Whisper (local)'])
        self.audio_input = QComboBox()
        self.audio_input.addItems(['Audio output', 'Microphone'])
        self.audio_input.setCurrentText(self.settings.get('audio_input', 'Audio output'))
        self.provider = QComboBox()
        self.provider.addItems(['llama.cpp', 'Ollama', 'Online'])
        self.provider.setCurrentText(self.settings['provider'])
        self.endpoint = QLineEdit(self.settings['endpoint'])
        self.model = QComboBox()
        self.model.setEditable(True)
        self.model.setCurrentText(self.settings['model'])
        refresh = QPushButton('Start provider / refresh models')
        refresh.clicked.connect(self.refresh_models)
        suggest = QPushButton('Choose a model automatically for target language')
        suggest.clicked.connect(self.auto_select)
        self.token = QLineEdit()
        self.token.setEchoMode(QLineEdit.Password)
        self.token.setPlaceholderText('API key or bearer access token')
        self.remember = QCheckBox('Save token locally (owner-only file)')
        self.tokens = load_tokens()   # a broken credentials.json counts as no saved key
        self.load_token()
        self.target = QComboBox()
        self.target.setEditable(True)
        self.target.addItems(LANGUAGES)
        self.target.setCurrentText(self.settings['target'])
        self.source = QComboBox()
        self.source.setEditable(True)
        self.source.addItems(['auto', 'en', 'de', 'fr', 'es', 'it', 'ja', 'zh', 'ko', 'ru', 'ar'])
        self.source.setCurrentText(self.settings['source'])
        self.output = QComboBox()
        saved_output = (self.settings.get('output') or '').strip()
        if saved_output:
            self.output.addItem(saved_output, saved_output)
            self.output.setCurrentIndex(0)
        outputs_button = QPushButton('Refresh audio devices')
        outputs_button.clicked.connect(lambda: self.send('outputs'))
        self.speech_model = QComboBox()
        self.speech_model.setEditable(True)
        self.speech_model.addItems(['tiny', 'base', 'small', 'medium', 'large-v3', 'turbo'])
        self.speech_model.setCurrentText(self.settings['speech_model'])
        self.noise = QCheckBox('Suppress noise + speech-band filter; speech detection always enabled')
        self.noise.setChecked(self.settings['noise_filter'])
        self.chunk = QSpinBox()
        self.chunk.setRange(3, 15)
        self.chunk.setValue(self.settings['chunk_seconds'])
        self.chunk.setSuffix(' seconds')
        self.font_size = QSpinBox()
        self.font_size.setRange(12, 64)
        self.font_size.setValue(self.settings['font_size'])
        self.caption_seconds = QSpinBox()
        self.caption_seconds.setRange(1, 120)
        self.caption_seconds.setValue(self.settings.get('caption_seconds', 5))
        self.caption_seconds.setSuffix(' seconds')
        self.transparency = QSpinBox()
        self.transparency.setRange(-1, 100)
        self.transparency.setSpecialValueText('Theme default')
        self.transparency.setValue(self.settings.get('background_transparency', -1))
        self.transparency.setSuffix('% transparent')
        self.border_width = QSpinBox()
        self.border_width.setRange(-1, 16)
        self.border_width.setSpecialValueText('Theme default')
        self.border_width.setValue(self.settings.get('border_width', -1))
        self.border_width.setSuffix(' px')
        self.history = QSpinBox()
        self.history.setRange(50, 5000)
        self.history.setValue(self.settings['history_lines'])
        for label, widget in [('Speech provider', self.speech_provider), ('Audio input type', self.audio_input),
                              ('Audio input device', self.output), ('', outputs_button),
                              ('Translation provider', self.provider), ('Endpoint (base URL or /v1)', self.endpoint),
                              ('API key / bearer authentication', self.token), ('', self.remember),
                              ('Translation model', self.model), ('', refresh), ('Target language', self.target), ('', suggest),
                              ('Source language (auto detects)', self.source), ('Whisper model', self.speech_model),
                              ('Noise filtering', self.noise), ('Audio chunk size', self.chunk),
                              ('Caption font size', self.font_size), ('Background transparency', self.transparency),
                              ('Caption display duration', self.caption_seconds),
                              ('Border thickness', self.border_width),
                              ('Retained caption paragraphs', self.history)]:
            self.form.addRow(label, widget)
        self.hint = QLabel()
        self.hint.setWordWrap(True)
        self.form.addRow(self.hint)
        self.update_hint()
        self.status = QLabel('Ready · select Audio output or Microphone explicitly')
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.status.hide()
        self.provider.currentTextChanged.connect(self.provider_changed)
        self.audio_input.currentTextChanged.connect(lambda _: self.send('outputs'))
        self.endpoint.editingFinished.connect(self.load_token)
        self.endpoint.textChanged.connect(lambda _: self.update_hint())
        self.font_size.valueChanged.connect(self.apply_appearance)
        self.transparency.valueChanged.connect(self.apply_appearance)
        self.border_width.valueChanged.connect(self.apply_appearance)
        self.text_color.currentIndexChanged.connect(self.apply_appearance)
        self.apply_appearance()
        self.theme_timer = QTimer(self)
        self.theme_timer.timeout.connect(self.apply_appearance)
        self.theme_timer.start(2000)
        self.caption_timer = QTimer(self)
        self.caption_timer.timeout.connect(self.expire_captions)
        self.caption_timer.start(100)
        self.send('outputs')

    def clear_captions(self):
        self.caption_entries.clear()
        self.captions.clear()

    def render_captions(self):
        scroll = self.captions.verticalScrollBar()
        position = scroll.value()
        self.captions.setPlainText('\n\n'.join(text for _, text in self.caption_entries))
        scroll.setValue(scroll.maximum() if self.scroll.isChecked() else position)

    def expire_captions(self):
        cutoff = time.monotonic() - self.caption_seconds.value()
        retained = [(created, text) for created, text in self.caption_entries if created > cutoff]
        if len(retained) != len(self.caption_entries):
            self.caption_entries = retained
            self.render_captions()

    def set_status(self, text):
        text = str(text)[:MAX_STATUS_CHARS]
        self.status.setText(text)

    def overlay_visible(self):
        return self.layer_open if self.layer_mode else self.isVisible()

    def show_overlay(self):
        if not self.layer_mode:
            self.show()
            return
        if not self.layer_open:
            self.overlay_seen = time.monotonic()
        self.layer_open = True

    def watch_overlay(self):
        """The shell polls while it shows the captions; without polls (extension disabled,
        shell restarted) nobody sees them, so capture stops."""
        if self.layer_open and not self.closing and time.monotonic() - self.overlay_seen > OVERLAY_TIMEOUT:
            self.layer_open = False
            self.set_status('The caption window is gone. Check that the Maprisma Video Translator panel applet is running, then press Start.')
            if self.running:
                self.last_error = 'The caption window disappeared'
                self.stop_capture()

    def overlay_state(self):
        theme = read_theme(self.accent)
        transparency = self.transparency.value()
        width = self.border_width.value()
        text, back = caption_colors(theme, self.text_color.currentData(), self.auto_bright)
        return dict(open=self.layer_open, text=self.captions.toPlainText()[-MAX_OVERLAY_TEXT:], status=self.status.text(), caption_received=self.caption_received,
                    theme=theme | dict(foreground=text, background=back), text_color=self.text_color.currentData(),
                    font_size=self.font_size.value(), auto_scroll=self.scroll.isChecked(),
                    background_transparency=theme['background_transparency'] if transparency < 0 else transparency,
                    border_width=theme['border_width'] if width < 0 else width,
                    width=self.width(), height=self.height())

    def showEvent(self, event):
        super().showEvent(event)
        self.border_focused = True
        self.apply_appearance()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.ActivationChange and hasattr(self, 'border_width'):
            self.border_focused = self.isActiveWindow()
            self.apply_appearance()

    def apply_appearance(self):
        self.captions.setFont(QFont('sans-serif', self.font_size.value()))
        self.setMinimumHeight(QFontMetrics(self.captions.font()).lineSpacing() * 3 + 28)
        theme = read_theme(self.accent)
        text, back = caption_colors(theme, self.text_color.currentData(), self.auto_bright)
        background = QColor(back)
        foreground = QColor(text)
        accent = QColor(theme['accent'])
        palette = self.palette()
        for role, color in ((QPalette.Window, background), (QPalette.Base, background), (QPalette.Button, background.lighter(140)),
                            (QPalette.WindowText, foreground), (QPalette.Text, foreground), (QPalette.ButtonText, foreground),
                            (QPalette.Highlight, accent), (QPalette.HighlightedText, background)):
            palette.setColor(role, color)
        self.setPalette(palette)
        transparency = self.transparency.value()
        if transparency < 0:
            transparency = theme['background_transparency']
        width = self.border_width.value()
        if width < 0:
            width = theme['border_width']
        alpha = round(255 * (100 - transparency) / 100)
        border_color = theme['border_color'] if self.border_focused else 'transparent'
        self.centralWidget().setStyleSheet(
            f'QWidget#videoTransSurface {{ background: rgba({background.red()}, {background.green()}, {background.blue()}, {alpha}); '
            f'border: {width}px solid {border_color}; }} '
            f'QTextEdit#videoTransCaptions {{ background: transparent; color: {foreground.name()}; border: none; padding: 12px; }} '
            'QWidget#videoTransSurface > QWidget { background: transparent; } '
            f'QLabel, QCheckBox {{ color: {foreground.name()}; }} '
            'QTabWidget::pane { background: transparent; border: none; }')
        self.captions.viewport().setAutoFillBackground(False)

    def token_id(self):
        return self.provider.currentText() + ' ' + self.endpoint.text().strip().rstrip('/')

    def load_token(self):
        value = self.tokens.get(self.token_id(), '')
        self.token.setText(value)
        self.remember.setChecked(bool(value))

    def update_hint(self):
        destination = destination_hint(self.endpoint.text().strip(), self.provider.currentText())
        lines = [
            destination,
            'Authentication accepts API keys or existing bearer tokens; browser OAuth login is not included.',
            'Each caption expires after the selected display duration.',
        ]
        self.hint.setText('\n'.join(line for line in lines if line))

    def provider_changed(self, name):
        self.endpoint.setText({'llama.cpp': 'http://127.0.0.1:8080', 'Ollama': 'http://127.0.0.1:11434',
                               'Online': 'https://api.openai.com/v1'}[name])
        self.model.clear()
        self.load_token()
        self.update_hint()

    def current_settings(self):
        return dict(provider=self.provider.currentText(), endpoint=self.endpoint.text().strip(),
                    speech_provider=self.speech_provider.currentText(), audio_input=self.audio_input.currentText(),
                    model=self.model.currentText().strip(), target=self.target.currentText().strip(),
                    source=self.source.currentText().strip(), speech_model=self.speech_model.currentText().strip(),
                    chunk_seconds=self.chunk.value(), noise_filter=self.noise.isChecked(),
                    font_size=self.font_size.value(), caption_seconds=self.caption_seconds.value(), background_transparency=self.transparency.value(),
                    border_width=self.border_width.value(), history_lines=self.history.value(),
                    output=self.output.currentData() or '', auto_scroll=self.scroll.isChecked(),
                    text_color=self.text_color.currentData())

    def save(self):
        self.settings = self.current_settings()
        self.settings.update(width=self.width(), height=self.height())
        save_json(CONFIG / 'settings.json', self.settings)
        if self.remember.isChecked() and self.token.text():
            self.tokens[self.token_id()] = self.token.text()
        else:
            self.tokens.pop(self.token_id(), None)
        save_json(CONFIG / 'credentials.json', self.tokens)

    def send(self, action):
        if self.stopping:
            return False
        # Before anything else, also when a worker already runs: a controller left running through
        # an app update hands no new action to its worker (its code, and the worker's, may predate
        # the installed version), and an idle pre-update worker is stopped (runtime_check.worker_gate).
        idle = action in ('start', 'download') or not (self.running or self.starting or self.downloading)
        gate = runtime_check.worker_gate(STARTED_CODE, self.process.state() != QProcess.NotRunning, idle)
        if gate:
            self.updated = True
            self.last_error = runtime_check.UPDATED_WHILE_RUNNING
            self.set_status(self.last_error)
            if gate == 'stop':
                self.stop_capture()
            return False
        if self.process.state() == QProcess.NotRunning and (self.worker_scope or self.owned_services):
            # The previous worker's processes or service are not confirmed gone yet.
            self.end_worker_units()
            self.set_status('Still ending the previous speech worker · try again in a moment.')
            return False
        if action in ('start', 'download', 'models', 'suggest'):
            self.last_error = ''
        if self.process.state() == QProcess.NotRunning:
            # Each worker start checks the runtime's receipt again (for the message): setup may
            # have removed or be rebuilding the runtime since the controller started. The worker
            # itself is started through a fresh `runtime_check.py exec` (runtime_check.command),
            # so the receipt is checked by the verifier as it is on disk now.
            if not runtime_check.verified():
                self.set_status(runtime_check.NEEDS_SETUP)
                return False
            self.buffer.clear()
            self.forced_stop = False
            self.worker_scope = 'video-trans-worker-' + os.urandom(8).hex() + '.scope'
            self.process.start('systemd-run', ['--user', '--scope', '--quiet', '--collect',
                                               '--unit=' + self.worker_scope, '-p', 'TimeoutStopSec=' + SCOPE_STOP_TIMEOUT,
                                               '--', *runtime_check.command('-u', Path(__file__).with_name('backend.py'))])
            if not self.process.waitForStarted(3000):
                self.worker_scope = None
                self.set_status('Worker failed to start. Press Set up now in the Maprisma Video Translator panel menu.')
                return False
        data = dict(action=action, settings=self.current_settings(), token=self.token.text())
        self.process.write((json.dumps(data) + '\n').encode())
        if action in ('models', 'suggest') and not self.starting and not self.downloading:
            # These may start a provider service; the deadline covers the newest of them.
            # The deadline always runs for the oldest pending one.
            self.provider_requests.append(time.monotonic())
            if not self.deadline.isActive():
                self.deadline.start(PROVIDER_DEADLINE_MS)
        return True

    def worker_error(self, error):
        if error == QProcess.FailedToStart:
            self.running = self.starting = False
            self.downloading = False
            self.start.setEnabled(True)
            self.stop.setEnabled(False)
            self.settings_widget.setEnabled(True)
            self.set_status(runtime_check.UPDATED_WHILE_RUNNING if self.updated else
                            'Worker failed to start. Press Set up now in the Maprisma Video Translator panel menu.')

    def refresh_models(self):
        self.save()
        self.set_status('Starting provider and discovering models…')
        self.stop.setEnabled(True)
        self.send('models')

    def auto_select(self):
        self.save()
        self.set_status('Discovering models and choosing a suggestion for the target language…')
        self.stop.setEnabled(True)
        self.send('suggest')

    def start_capture(self):
        if self.running or self.stopping or self.downloading:
            return
        self.checks = [dict(id=key, label=label, status='checking', detail='Checking…') for key, label in
                       [('target', 'Target language'), ('audio', 'Audio capture'), ('whisper', 'Whisper'),
                        ('provider', 'Translation provider'), ('model', 'Translation model')]]
        if not self.output.currentData() or not self.model.currentText().strip():
            for item in self.checks:
                if item['id'] == 'audio' and not self.output.currentData():
                    item.update(status='error', detail='Select an audio input device')
                elif item['id'] == 'model' and not self.model.currentText().strip():
                    item.update(status='error', detail='Select a translation model')
            self.set_status('Select an audio input device and translation model first.')
            return
        self.save()
        self.captions.document().setMaximumBlockCount(self.history.value())
        self.running = True
        self.starting = True
        self.set_status('Starting translation · loading Whisper and connecting to the provider…')
        self.start.setEnabled(False)
        self.stop.setEnabled(True)
        self.settings_widget.setEnabled(False)
        self.tabs.setCurrentIndex(0)
        if self.send('start') is False:
            self.worker_error(QProcess.FailedToStart)
        else:
            self.deadline.start(START_DEADLINE_MS)

    def stop_capture(self):
        if self.process.state() != QProcess.NotRunning:
            self.set_status('Stopping capture and releasing models…')
            self.process.write(b'{"action":"stop"}\n')
            self.stopping = True
            self.start.setEnabled(False)
            self.stop.setEnabled(False)
            self.deadline.stop()
            if not self.boundary.isActive():
                self.boundary.start(STOP_GRACE_MS)

    def provider_answered(self):
        if self.provider_requests and not self.starting and not self.downloading:
            self.provider_requests.popleft()
            if not self.provider_requests:
                self.deadline.stop()
            else:
                left = PROVIDER_DEADLINE_MS - int((time.monotonic() - self.provider_requests[0]) * 1000)
                self.deadline.start(max(0, left))

    def deadline_passed(self):
        # Startup or a download that does not finish in time is stopped like Stop.
        self.last_error = ('Startup took too long and was stopped' if self.starting else
                           'Download took too long and was stopped' if self.downloading else
                           'The provider did not answer in time and the worker was stopped')
        self.stop_capture()

    def worker_units(self):
        units = []
        if self.worker_scope and re.fullmatch(r'video-trans-worker-[0-9a-f]{16}\.scope', self.worker_scope):
            units.append(self.worker_scope)
        units += [unit for unit in self.owned_services if unit in OWNED_SERVICES]
        return units

    def end_worker_units(self):
        """Stops every process left in the worker's scope (TERM, KILL after 5 s) and the
        provider service it started, then checks that none of them is still active."""
        units = self.worker_units()
        if not units:
            self.worker_scope, self.owned_services = None, []
            return
        if self.cleanup.state() == QProcess.NotRunning:
            self.cleanup_attempts += 1
            self.cleanup.start('sh', ['-c', END_UNITS, 'sh', *units])
            self.cleanup_timer.start(CLEANUP_DEADLINE_MS)

    def cleanup_finished(self, code, status):
        self.cleanup_timer.stop()
        if code == 0 and status == QProcess.NormalExit:
            self.worker_scope, self.owned_services = None, []
            self.cleanup_attempts = 0
            if self.closing:
                QApplication.instance().quit()
            return
        units = ' and '.join(self.worker_units())
        if self.cleanup_attempts < CLEANUP_ATTEMPTS:
            self.set_status('Could not confirm that the previous speech worker stopped · retrying…')
            QTimer.singleShot(2000, self, self.end_worker_units)
            return
        # Bounded: report it and keep ownership, so no new worker starts next to it.
        self.cleanup_attempts = 0
        self.last_error = f'Could not stop {units}; check systemctl --user status. Start retries it.'
        self.set_status(self.last_error)
        if self.closing:
            QApplication.instance().quit()

    def force_stop(self):
        """The final boundary of Stop/Close: the worker did not exit by itself."""
        if self.process.state() == QProcess.NotRunning:
            return
        self.forced_stop = True
        self.set_status('Worker did not stop in time · ending it…')
        self.end_worker_units()

    def download_whisper(self):
        if self.running or self.stopping or self.downloading:
            return
        self.save()
        self.downloading = True
        self.download_progress = dict(model=self.speech_model.currentText(), downloaded=0, total=0,
                                      percent=None, phase='downloading')
        self.set_status('Downloading/checking Whisper ' + self.speech_model.currentText() + '…')
        if self.send('download') is False:
            self.downloading = False
            self.download_progress = None
        else:
            self.deadline.start(START_DEADLINE_MS)

    def toggle_compact(self):
        compact = self.tabs.isTabVisible(1)
        self.tabs.setTabVisible(1, not compact)
        self.tabs.tabBar().setVisible(not compact)
        self.tabs.setCurrentIndex(0)
        self.compact.setText('Settings' if compact else 'Caption mode')

    def read_events(self):
        self.buffer.extend(bytes(self.process.readAllStandardOutput()))
        while b'\n' in self.buffer:
            line, _, remainder = self.buffer.partition(b'\n')
            self.buffer = bytearray(remainder)
            try:
                event = json.loads(line)
            except ValueError:
                continue
            kind = event.get('type')
            if kind == 'check':
                row = {key: event[key] for key in ('id', 'label', 'status', 'detail')}
                if any(item['id'] == row['id'] for item in self.checks):
                    self.checks = [row if item['id'] == row['id'] else item for item in self.checks]
                else:
                    self.checks.append(row)
                if row['id'] == 'whisper' and row['status'] in ('ok', 'error'):
                    self.download_progress = None
            elif kind == 'owned_service':
                # Every one is kept until a cleanup confirms it stopped, also across provider switches.
                if event.get('unit') in OWNED_SERVICES and event['unit'] not in self.owned_services:
                    self.owned_services.append(event['unit'])
            elif kind == 'download_progress':
                model = str(event.get('model') or self.speech_model.currentText())[:40]
                downloaded = max(0, int(event.get('downloaded') or 0))
                total = max(0, int(event.get('total') or 0))
                raw_pct = event.get('percent')
                percent = max(0, min(100, int(raw_pct))) if isinstance(raw_pct, (int, float)) and not isinstance(raw_pct, bool) else None
                phase = 'verifying' if event.get('phase') == 'verifying' else 'downloading'
                self.download_progress = dict(model=model, downloaded=downloaded, total=total,
                                              percent=percent, phase=phase)
                if phase == 'verifying':
                    self.set_status(f'Verifying Whisper {model} checksums…')
                elif percent is not None:
                    self.set_status(f'Downloading Whisper {model}… {percent}%')
            elif kind == 'downloaded':
                self.downloading = False
                self.download_progress = None
                self.deadline.stop()
                self.set_status('Whisper ' + event['model'] + ' downloaded and ready. Press Start to translate.')
            elif kind == 'started':
                self.starting = False
                self.download_progress = None
                self.deadline.stop()
                self.set_status('Listening · waiting for speech from the selected audio device…')
            elif kind in ('error', 'status'):
                self.set_status(event['message'])
                if kind == 'error':
                    self.last_error = event['message']
                    self.provider_answered()
            elif kind == 'outputs':
                selected = self.output.currentData() or self.settings.get('output')
                self.output.clear()
                for output in event['outputs']:
                    self.output.addItem(output['label'], output['name'])
                index = self.output.findData(selected)
                if index >= 0:
                    self.output.setCurrentIndex(index)
            elif kind == 'models':
                self.provider_answered()
                self.models = clean_model_ids(event['models'])
                selected = self.model.currentText()
                self.model.clear()
                self.model.addItems(self.models)
                if selected:
                    self.model.setCurrentText(selected)
            elif kind == 'suggestion':
                self.provider_answered()
                self.models = clean_model_ids(event['models'])
                self.provider.setCurrentText(event['provider'])
                self.endpoint.setText(event['endpoint'])
                self.load_token()
                self.update_hint()
                self.model.clear()
                self.model.addItems(self.models)
                self.model.setCurrentText(event['model'] if event['model'] in self.models else '')
                self.set_status(event['reason'])
                self.save()
            elif kind == 'caption':
                self.caption_received = True
                self.expire_captions()
                self.caption_entries.append((time.monotonic(), str(event['text'])[:MAX_CAPTION_CHARS]))
                self.caption_entries = self.caption_entries[-self.history.value():]
                self.render_captions()
                self.set_status('Listening · detected ' + event['language'] + ' → ' + self.target.currentText())

    def finished(self, code, status):
        self.deadline.stop()
        self.provider_requests.clear()
        self.boundary.stop()
        # Whatever the worker left (normally nothing): its scope and the service it started.
        self.end_worker_units()
        if self.starting and not self.closing:
            for item in self.checks:
                if item['status'] == 'checking':
                    item.update(status='error', detail='Startup could not complete this check')
        was_downloading = self.downloading
        was_stopping = self.stopping
        self.running = False
        self.starting = False
        self.downloading = False
        self.download_progress = None
        self.stopping = False
        self.start.setEnabled(True)
        self.stop.setEnabled(False)
        self.settings_widget.setEnabled(True)
        if self.closing:
            self.close()
            if not self.worker_units():
                QApplication.instance().quit()  # otherwise cleanup_finished quits once confirmed
        elif code != 0:
            self.set_status('Worker exited unexpectedly. Check provider configuration and restart.')
        elif self.last_error:
            self.set_status(self.last_error + ' · worker stopped')
        elif was_downloading and was_stopping:
            self.set_status('Whisper download cancelled.')
        else:
            self.set_status('Stopped · speech worker exited; captions retained')

    def closeEvent(self, event):
        self.closing = True
        self.layer_open = False
        self.save()
        if self.process.state() != QProcess.NotRunning:
            self.closing = True
            self.hide()
            self.stop_capture()
            event.ignore()
        else:
            event.accept()
            if self.worker_units():
                self.end_worker_units()  # cleanup_finished quits once nothing is left
            elif self.closing:
                QApplication.instance().quit()

    def track_overlay(self, request):
        """Each poll from the shell: the caption window is shown, the desktop accent colour and,
        for the automatic text colour, the mean brightness (0..1) of the video just above the
        captions. The shell measures it in memory; nothing else of the screen comes here."""
        self.overlay_seen = time.monotonic()
        accent = request.get('accent')
        if isinstance(accent, str) and accent.startswith('#'):
            accent = accent.lower()
        if (accent in ACCENTS or (isinstance(accent, str) and HEX_COLOR.match(accent))) and accent != self.accent:
            self.accent = accent
            self.apply_appearance()
        luminance = request.get('luminance')
        if self.text_color.currentData() != 'auto' or isinstance(luminance, bool) or not isinstance(luminance, (int, float)):
            return
        bright = auto_bright(self.auto_bright, min(1.0, max(0.0, float(luminance))))
        if bright != self.auto_bright:
            self.auto_bright = bright
            self.apply_appearance()

    def set_text_color(self, value):
        """Select a preset or custom '#rrggbb' caption colour (callers validate)."""
        for option in text_color_options(value):
            if self.text_color.findData(option['value']) < 0:
                self.text_color.addItem(option['label'], option['value'])
        self.text_color.setCurrentIndex(self.text_color.findData(value))

    def snapshot(self):
        settings = self.current_settings()
        return dict(settings=settings, models=self.models, checks=self.checks,
                    destination=endpoint_destination(settings['endpoint'], settings.get('provider', '')),
                    outputs=[dict(name=self.output.itemData(i), label=self.output.itemText(i)) for i in range(self.output.count())],
                    running=self.running, starting=self.starting, downloading=self.downloading,
                    download_progress=self.download_progress, stopping=self.stopping, overlay=self.overlay_visible(),
                    key_ready=bool(self.token.text()), remember_token=self.remember.isChecked(),
                    status=self.status.text(), text_colors=text_color_options(self.text_color.currentData()))

    def configure(self, request):
        values = request.get('settings', {})
        if not isinstance(values, dict):
            raise ValueError('Settings must be an object')
        if self.running or self.downloading:
            values = {key: value for key, value in values.items() if key in
                      ('font_size', 'caption_seconds', 'background_transparency', 'border_width', 'history_lines', 'auto_scroll', 'text_color')}
        for key, field in [('provider', self.provider), ('audio_input', self.audio_input),
                           ('model', self.model), ('target', self.target), ('source', self.source), ('speech_model', self.speech_model)]:
            if key in values:
                field.setCurrentText(str(values[key]))
        if 'endpoint' in values:
            endpoint = str(values['endpoint']).strip()
            if endpoint != self.endpoint.text():
                self.endpoint.setText(endpoint)
                self.load_token()
        # provider/endpoint changes clear the model, so restore it last.
        if 'model' in values:
            self.model.setCurrentText(str(values['model']))
        if 'output' in values:
            value = str(values['output'])
            index = self.output.findData(value)
            if index < 0 and value:
                self.output.addItem(value, value)
                index = self.output.findData(value)
            self.output.setCurrentIndex(index)
        for key, field in [('chunk_seconds', self.chunk), ('font_size', self.font_size),
                           ('caption_seconds', self.caption_seconds),
                           ('background_transparency', self.transparency), ('border_width', self.border_width),
                           ('history_lines', self.history)]:
            if key in values:
                field.setValue(int(values[key]))
        if 'noise_filter' in values:
            self.noise.setChecked(bool(values['noise_filter']))
        if 'text_color' in values:
            if not valid_text_color(values['text_color']):
                raise ValueError('Caption text colour must be a preset name or #rrggbb')
            self.set_text_color(values['text_color'])
        if 'auto_scroll' in values:
            self.scroll.setChecked(bool(values['auto_scroll']))
        if 'token' in request:
            self.token.setText(str(request['token']))
        if 'remember_token' in request:
            self.remember.setChecked(bool(request['remember_token']))
        self.captions.document().setMaximumBlockCount(self.history.value())
        self.save()
        self.update_hint()
        self.apply_appearance()
        self.expire_captions()

    def brief_state(self):
        """What the bar widget polls every 2 s: a small, fixed-shape reply (no model list,
        status or check text), since the shell reads it without a line-length cap."""
        target = self.target.currentText()
        # code: the installed code this controller started with; the bridge sends a pre-update
        # controller only read and teardown requests (bridge.for_current_controller).
        return dict(running=self.running is True, starting=self.starting is True,
                    settings=dict(target=target if target in LANGUAGES else ''), code=STARTED_CODE)

    def handle_request(self, request):
        action = request.get('action', 'state')
        if request.get('hold') is True:
            self.held_until = time.monotonic() + 5
        if action == 'brief':
            return self.brief_state()
        if action == 'overlay-state':
            self.track_overlay(request)
            return self.overlay_state()
        elif action == 'overlay-geometry':
            self.resize(max(430, min(6000, int(request['width']))), max(124, min(4000, int(request['height']))))
            self.save()
        elif action == 'configure':
            self.configure(request)
        elif action == 'toggle':
            if self.overlay_visible():
                self.close()
            else:
                self.show_overlay()
                if not self.layer_mode or self.layer_open:
                    self.start_capture()
        elif action == 'start':
            self.show_overlay()
            if not self.layer_mode or self.layer_open:
                self.start_capture()
        elif action == 'stop':
            self.close()
        elif action == 'download':
            model = request.get('speech_model')
            if isinstance(model, str) and model and not (self.running or self.stopping or self.downloading):
                self.configure({'settings': {'speech_model': model}})
            self.download_whisper()
        elif action == 'cancel-download':
            self.stop_capture()
        elif action == 'models':
            self.refresh_models()
        elif action == 'suggest':
            self.auto_select()
        elif action == 'outputs':
            self.send('outputs')
        elif action == 'show':
            self.show_overlay()
            if not self.layer_mode:
                self.raise_()
                self.activateWindow()
        elif action == 'clear':
            self.clear_captions()
        elif action == 'close' or (action == 'release' and not self.overlay_visible() and time.monotonic() > self.held_until):
            self.closing = True
            self.close()
        return self.snapshot()


MAX_REQUEST = 65536   # bytes of one request line on the controller socket


def start_lock(wait=5.0):
    """Lets one controller start at a time: it checks for a running controller and binds the
    socket while holding this lock, so a second start never removes a first one's fresh
    socket. Returns the descriptor; closing it releases the lock."""
    from core import runtime_dir
    path = runtime_dir() / f'video-trans-controller-{os.getuid()}.lock'
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise RuntimeError('Refusing a controller lock that is not a private regular file.')
        end = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fd
            except BlockingIOError:
                if time.monotonic() > end:
                    raise RuntimeError('Another caption controller is starting; try again.') from None
                time.sleep(0.05)
    except BaseException:
        os.close(fd)
        raise


def main():
    # A hidden controller: no window on the desktop, so no compositor connection either.
    os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
    app = QApplication(sys.argv)
    app.setApplicationName('Maprisma Video Translator')
    app.setDesktopFileName('video-trans')
    app.setQuitOnLastWindowClosed(False)
    palette = QPalette()
    for role, color in ((QPalette.Window, '#20232b'), (QPalette.WindowText, '#e8eaf0'),
                        (QPalette.Base, '#15171c'), (QPalette.AlternateBase, '#292e38'),
                        (QPalette.Text, '#e8eaf0'), (QPalette.Button, '#303641'),
                        (QPalette.ButtonText, '#e8eaf0'), (QPalette.Highlight, '#336d79'),
                        (QPalette.HighlightedText, '#ffffff'), (QPalette.PlaceholderText, '#9097a5')):
        palette.setColor(role, QColor(color))
    app.setStyle('Fusion')
    app.setPalette(palette)
    # Per-user local socket: activating twice raises the existing window.
    from bridge import socket_path
    name = socket_path()
    lock = start_lock()
    try:
        socket = QLocalSocket()
        socket.connectToServer(name)
        if socket.waitForConnected(300):
            if not peer_fd_is_me(socket.socketDescriptor()):
                raise RuntimeError('The Maprisma Video Translator socket belongs to another user account; refusing to use it.')
            socket.write(b'{"action":"state"}\n' if '--controller' in sys.argv else b'{"action":"show"}\n')
            socket.waitForBytesWritten(300)
            return 0
        QLocalServer.removeServer(name)
        server = QLocalServer()
        server.setSocketOptions(QLocalServer.UserAccessOption)
        if not server.listen(name):
            raise RuntimeError('Could not create Maprisma Video Translator activation socket')
    finally:
        os.close(lock)   # bound (or another controller answers): the next start finds it
    window = Window()
    connections = set()
    def activate():
        connection = server.nextPendingConnection()
        if not connection:
            return
        if not peer_fd_is_me(connection.socketDescriptor()):
            connection.abort()   # the folder and 0700 socket already keep others out; checked anyway
            connection.deleteLater()
            return
        connections.add(connection)
        data = bytearray()
        def receive():
            data.extend(bytes(connection.readAll()))
            # One request per line. "keep": true leaves the connection open for the
            # next request (the bar widget's running-state watch); otherwise close.
            while b'\n' in data:
                line, _, rest = bytes(data).partition(b'\n')
                data[:] = rest
                if len(line) > MAX_REQUEST:   # never parsed
                    connection.disconnectFromServer()
                    return
                keep = False
                try:
                    request = json.loads(line)
                    keep = isinstance(request, dict) and request.get('keep') is True
                    response = window.handle_request(request)
                except (ValueError, TypeError, AttributeError, KeyError, OverflowError, OSError) as exc:
                    response = dict(error=str(exc) if not isinstance(exc, KeyError) else f'Missing value {exc}')
                connection.write((json.dumps(response) + '\n').encode())
                connection.flush()
                if not keep:
                    connection.disconnectFromServer()
                    return
            if len(data) > MAX_REQUEST:
                connection.disconnectFromServer()
        connection.readyRead.connect(receive)
        connection.disconnected.connect(lambda: connections.discard(connection))
        connection.disconnected.connect(connection.deleteLater)
        receive()
    server.newConnection.connect(activate)
    signal.signal(signal.SIGTERM, lambda *_: window.close())
    signal.signal(signal.SIGINT, lambda *_: window.close())
    timer = QTimer()
    timer.timeout.connect(lambda: None)
    timer.start(200)
    if '--controller' not in sys.argv:
        window.show_overlay()
    return app.exec()


if __name__ == '__main__':
    sys.exit(main())
