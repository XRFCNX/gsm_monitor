"""Qt GUI for the GSM monitor — all widget code and callbacks."""
import datetime, gc, math, os, subprocess, time
import numpy as np
from PyQt5 import Qt
from PyQt5.QtWidgets import QShortcut, QTableWidgetItem
from PyQt5.QtGui import QKeySequence
from gnuradio import gsm as _gsm
from .constants import *
from .utils import timestamped_path, save_session

def _as_qwidget(block):
    if isinstance(block, Qt.QWidget): return block
    qw = getattr(block, "qwidget", None)
    if callable(qw):
        w = qw()
        if isinstance(w, Qt.QWidget): return w
        try: from PyQt5 import sip as _sip
        except ImportError: import sip as _sip
        return _sip.wrapinstance(int(w), Qt.QWidget)
    return block.pyqwidget()

class FlippedWaterfallWidget(Qt.QWidget):
    def __init__(self, row_queue, fft_size, freq_low, freq_high, colormap="Viridis"):
        super().__init__()
        self._queue, self._fft_size = row_queue, fft_size
        self._freq_low, self._freq_high = freq_low, freq_high
        self._db_min, self._db_max = -100.0, 10.0
        self._max_rows = 500
        self._image_buffer = np.zeros((self._max_rows, fft_size, 4), dtype=np.uint8)
        self._image_buffer[:, :, 3] = 255
        self.set_lut(colormap)
        self.setMinimumHeight(200)
        self._timer = Qt.QTimer(self); self._timer.timeout.connect(self._drain); self._timer.start(33)

    def set_lut(self, name): self._lut = COLORMAPS.get(name, COLORMAPS["Viridis"])
    def set_frequency_range(self, lo, hi): self._freq_low, self._freq_high = lo, hi; self.update()

    def _drain(self):
        if not self._queue: return
        rows = []
        for _ in range(100):
            try: rows.append(self._queue.popleft())
            except IndexError: break
        if not rows: return
        n = len(rows)
        batch = np.array(rows[::-1], dtype=np.float32)
        t = np.clip(((batch - self._db_min) * (255.0 / (self._db_max - self._db_min))).astype(np.int32), 0, 255)
        colors = self._lut[t]
        arr = np.zeros((n, self._fft_size, 4), dtype=np.uint8); arr[:, :, 3] = 255
        arr[:, :, 0] = colors[:, :, 2]; arr[:, :, 1] = colors[:, :, 1]; arr[:, :, 2] = colors[:, :, 0]
        if n >= self._max_rows: self._image_buffer.fill(0); self._image_buffer[:, :, 3] = 255
        else: self._image_buffer[n:] = self._image_buffer[:-n]
        self._image_buffer[:n] = arr; self.update()

    def paintEvent(self, event):
        p = Qt.QPainter(self)
        if self.width() > 0 and self.height() > 0:
            img = Qt.QImage(self._image_buffer.data, self._fft_size, self._max_rows, self._fft_size * 4, Qt.QImage.Format_RGB32)
            p.drawImage(0, 0, img.scaled(self.width(), self.height(), Qt.Qt.IgnoreAspectRatio, Qt.Qt.SmoothTransformation))
        p.setPen(Qt.Qt.white); p.drawText(6, 16, "GSM Waterfall")
        p.end()

class MonitorWindow(Qt.QWidget):
    def __init__(self, flowgraph, initial_state, qapp, options):
        super().__init__()
        self.fg, self.qapp, self.options = flowgraph, qapp, options
        self._current_freq_hz = int(initial_state.get('fc') or 935.0e6)
        self._band_low, self._band_high, self._band_steps = BAND_LOW_HZ, BAND_HIGH_HZ, BAND_STEPS
        self._audio_proc = None
        
        self._retune_timer = Qt.QTimer(self); self._retune_timer.setSingleShot(True); self._retune_timer.timeout.connect(self._do_retune)
        self._status_timer = Qt.QTimer(self); self._status_timer.setSingleShot(True); self._status_timer.timeout.connect(lambda: self._status_bar.setText(""))
        self._update_timer = Qt.QTimer(self); self._update_timer.timeout.connect(self._on_tick)

        self._tshark_proc = Qt.QProcess(self)
        self._tshark_proc.readyReadStandardOutput.connect(self._on_tshark_output)
        self._tshark_proc.readyReadStandardError.connect(self._on_tshark_stderr)
        self._tshark_proc.errorOccurred.connect(self._on_tshark_error)

        self._build_ui(initial_state)
        self._install_shortcuts()
        self._update_timer.start(100)
        self._set_decoder_controls_enabled(False)
        self._refresh_decoder_status()
        self._apply_freq(self._current_freq_hz, retune='now')
        self._start_tshark()

    def _build_ui(self, initial_state):
        self.setWindowTitle("gr-gsm Live Monitor"); self.setMinimumSize(1100, 700); self.resize(1400, 900)

        top_bar = Qt.QHBoxLayout()
        top_bar.addWidget(Qt.QLabel("<b>Signal</b>"))
        self._s_meter = Qt.QProgressBar(); self._s_meter.setRange(0, 100); self._s_meter.setFormat("--")
        top_bar.addWidget(self._s_meter, 1)
        self._gsmtap_label = Qt.QLabel("UDP: 127.0.0.1:4729 (0 msgs)"); self._gsmtap_label.setStyleSheet("padding: 0 10px; color: #888;")
        top_bar.addWidget(self._gsmtap_label)
        self._wireshark_btn = Qt.QPushButton("Launch Wireshark"); self._wireshark_btn.clicked.connect(self._launch_wireshark)
        top_bar.addWidget(self._wireshark_btn)

        left_panel = Qt.QWidget()
        ll = Qt.QVBoxLayout(left_panel)
        self.left_panel_layout = ll
        
        top_ctrl_layout = Qt.QHBoxLayout()
        top_ctrl_layout.addWidget(self._build_transport(), 1)
        top_ctrl_layout.addWidget(self._build_tuning(initial_state), 2)
        top_ctrl_layout.addWidget(self._build_net_info(), 1)
        ll.addLayout(top_ctrl_layout)
        
        self._freq_sink_widget = _as_qwidget(self.fg.freq_sink)
        self._freq_sink_widget.mouseDoubleClickEvent = self._on_spectrum_double_click
        ll.addWidget(self._freq_sink_widget, 3)

        wf_ctrl = Qt.QHBoxLayout()
        wf_ctrl.addWidget(Qt.QLabel("<b>Waterfall</b>"))
        wf_ctrl.addStretch(1)
        self._waterfall_toggle_btn = Qt.QPushButton("Hide")
        self._waterfall_toggle_btn.setCheckable(True)
        self._waterfall_toggle_btn.setFixedWidth(60)
        self._waterfall_toggle_btn.toggled.connect(lambda checked: self._waterfall_widget.setVisible(not checked))
        wf_ctrl.addWidget(self._waterfall_toggle_btn)
        ll.addLayout(wf_ctrl)

        self._waterfall_widget = FlippedWaterfallWidget(self.fg.waterfall_queue, 1024, self._current_freq_hz - 500e3, self._current_freq_hz + 500e3)
        ll.addWidget(self._waterfall_widget, 3)

        log_ctrl = Qt.QHBoxLayout()
        self._search_edit = Qt.QLineEdit(); self._search_edit.setPlaceholderText("Search log...")
        self._search_edit.textChanged.connect(self._rebuild_log)
        self._ts_filter = Qt.QComboBox(); self._ts_filter.addItems(["All TS"] + [str(i) for i in range(8)])
        self._ts_filter.currentIndexChanged.connect(self._rebuild_log)
        self._log_dropped_label = Qt.QLabel(""); self._log_dropped_label.setStyleSheet("color: red;")
        clear_btn = Qt.QPushButton("Clear"); clear_btn.clicked.connect(self._clear_log)
        log_ctrl.addWidget(self._search_edit, 2); log_ctrl.addWidget(self._ts_filter, 1); log_ctrl.addWidget(self._log_dropped_label); log_ctrl.addWidget(clear_btn)
        ll.addLayout(log_ctrl)
        
        self._log_panel = Qt.QPlainTextEdit(); self._log_panel.setReadOnly(True); self._log_panel.setMaximumBlockCount(3000); self._log_panel.setFont(Qt.QFont("Monospace", 9))
        self._log_history = []
        ll.addWidget(self._log_panel, 2)

        right_panel = Qt.QWidget(); rl = Qt.QVBoxLayout(right_panel)
        rl.addWidget(self._build_rf(initial_state))
        rl.addWidget(self._build_scan())
        rl.addWidget(self._build_decoder(initial_state))
        rl.addWidget(self._build_tch(initial_state))
        rl.addWidget(self._build_capture())
        rl.addStretch(1)

        scroll = Qt.QScrollArea(); scroll.setWidget(right_panel); scroll.setWidgetResizable(True); scroll.setMinimumWidth(380)
        splitter = Qt.QSplitter(Qt.Qt.Horizontal); splitter.addWidget(left_panel); splitter.addWidget(scroll); splitter.setSizes([900, 450])

        self._status_bar = Qt.QLabel(""); self._status_bar.setStyleSheet("color: #666; padding: 2px; background: #f4f4f4;")
        outer = Qt.QVBoxLayout(self); outer.addLayout(top_bar); outer.addWidget(splitter, 1); outer.addWidget(self._status_bar)
        self.show()

    def _start_tshark(self):
        self._tshark_proc.kill()
        self._tshark_proc.waitForFinished(100)
        
        self._info_mcc.setText("Searching...")
        self._info_mnc.setText("")
        self._info_lac.setText("")
        self._info_cid.setText("")

        args = [
            "-l", "-i", "lo", "-f", "udp port 4729",
            "-Y", "gsm_a.dtap.msg_rr_type == 0x1b",
            "-T", "fields", "-e", "e212.lai.mcc", "-e", "e212.lai.mnc",
            "-e", "gsm_a.lac", "-e", "gsm_a.bssmap.cell_ci", "-E", "separator=,"
        ]
        self._tshark_proc.start("tshark", args)
        if not self._tshark_proc.waitForStarted(1000):
            self._info_mcc.setText("tshark missing")

    def _on_tshark_error(self, error):
        if error == Qt.QProcess.FailedToStart:
            self._info_mcc.setText("tshark missing")
            self._set_status("tshark not found. Install it for Network Info.", 5000)

    def _on_tshark_stderr(self):
        err = self._tshark_proc.readAllStandardError().data().decode("utf-8", errors="ignore")
        if err and "permission" in err.lower():
            self._info_mcc.setText("Need sudo")
            self._info_mnc.setText("Permission denied")

    def _on_tshark_output(self):
        data = self._tshark_proc.readAllStandardOutput().data().decode("utf-8", errors="ignore")
        for line in data.splitlines():
            line = line.strip()
            if not line: continue
            parts = line.split(",")
            if len(parts) >= 4:
                mcc, mnc, lac, cid = parts[0].strip(), parts[1].strip(), parts[2].strip(), parts[3].strip()
                if lac.startswith("0x"):
                    try: lac = str(int(lac, 16))
                    except: pass
                if cid.startswith("0x"):
                    try: cid = str(int(cid, 16))
                    except: pass
                if mcc and mnc:
                    self._info_mcc.setText(mcc); self._info_mnc.setText(mnc)
                    self._info_lac.setText(lac); self._info_cid.setText(cid)

    def _build_transport(self):
        gb = Qt.QGroupBox("Transport"); l = Qt.QVBoxLayout()
        row = Qt.QHBoxLayout()
        self._pause_btn = Qt.QPushButton("\u23f8 Pause"); self._pause_btn.setCheckable(True); self._pause_btn.setMinimumHeight(30); self._pause_btn.setStyleSheet("font-weight: bold; font-size: 12px;")
        self._pause_btn.toggled.connect(self._on_pause_toggled)
        self._state_label = Qt.QLabel("\u25cf Running"); self._state_label.setStyleSheet("color: green; font-weight: bold;")
        row.addWidget(self._pause_btn, 1); row.addWidget(self._state_label); l.addLayout(row)
        self._freq_big_label = Qt.QLabel("---.--- MHz"); self._freq_big_label.setStyleSheet("font-size: 18px; font-weight: bold; color: #0f0; background-color: #222; padding: 4px; border-radius: 4px;")
        self._freq_big_label.setAlignment(Qt.Qt.AlignCenter); l.addWidget(self._freq_big_label)
        gb.setLayout(l); return gb

    def _build_tuning(self, state):
        gb = Qt.QGroupBox("Tuning"); l = Qt.QVBoxLayout()
        row1 = Qt.QHBoxLayout(); row1.addWidget(Qt.QLabel("Preset:"))
        self._preset_combo = Qt.QComboBox(); self._preset_combo.addItems(list(BAND_PRESETS.keys())); self._preset_combo.currentTextChanged.connect(self._on_preset_changed)
        row1.addWidget(self._preset_combo, 1); l.addLayout(row1)
        self._band_slider = Qt.QSlider(Qt.Qt.Horizontal); self._band_slider.setMinimum(0); self._band_slider.setMaximum(self._band_steps)
        self._band_slider.valueChanged.connect(self._on_band_slider); self._band_slider.sliderReleased.connect(self._do_retune_now); l.addWidget(self._band_slider)
        row2 = Qt.QHBoxLayout(); row2.addWidget(Qt.QLabel("Freq (MHz):"))
        self._freq_spin = Qt.QDoubleSpinBox(); self._freq_spin.setRange(BAND_LOW_HZ/1e6, BAND_HIGH_HZ/1e6); self._freq_spin.setDecimals(3); self._freq_spin.setSuffix(" MHz")
        self._freq_spin.setSingleStep(0.2)
        self._freq_spin.setValue((state.get('fc') or 935.0e6)/1e6); self._freq_spin.valueChanged.connect(self._on_freq_spin)
        row2.addWidget(self._freq_spin, 1); row2.addWidget(Qt.QLabel("ARFCN:"))
        self._arfcn_spin = Qt.QSpinBox(); self._arfcn_spin.setRange(0, 1023); self._arfcn_spin.valueChanged.connect(self._on_arfcn_changed)
        row2.addWidget(self._arfcn_spin, 1); l.addLayout(row2)
        gb.setLayout(l); return gb

    def _build_net_info(self):
        gb = Qt.QGroupBox("Network Info"); l = Qt.QFormLayout()
        self._info_mcc = Qt.QLabel("---"); self._info_mnc = Qt.QLabel("---"); self._info_lac = Qt.QLabel("---")
        self._info_cid = Qt.QLabel("---")
        l.addRow("MCC:", self._info_mcc); l.addRow("MNC:", self._info_mnc); l.addRow("LAC:", self._info_lac); l.addRow("CID:", self._info_cid)
        gb.setLayout(l); return gb

    def _build_rf(self, state):
        gb = Qt.QGroupBox("Hardware / RF"); l = Qt.QVBoxLayout()
        row1 = Qt.QHBoxLayout(); row1.addWidget(Qt.QLabel("Device:"))
        self._sdr_combo = Qt.QComboBox(); self._sdr_combo.addItems(list(SDR_HARDWARE.keys())); self._sdr_combo.currentTextChanged.connect(self._on_decoder_field_changed)
        row1.addWidget(self._sdr_combo, 1); l.addLayout(row1)
        row2 = Qt.QHBoxLayout(); row2.addWidget(Qt.QLabel("Sample Rate:"))
        self._samp_combo = Qt.QComboBox(); self._samp_combo.addItems(["1.0 Msps", "1.024 Msps", "1.4 Msps", "1.8 Msps", "2.0 Msps"])
        self._samp_combo.setCurrentText("1.0 Msps"); self._samp_combo.currentTextChanged.connect(self._on_decoder_field_changed)
        row2.addWidget(self._samp_combo, 1); l.addLayout(row2)
        row3 = Qt.QHBoxLayout(); row3.addWidget(Qt.QLabel("Gain (0=auto):"))
        self._gain_spin = Qt.QSpinBox(); self._gain_spin.setRange(0, 50); self._gain_spin.setSuffix(" dB"); self._gain_spin.setValue(state.get('sdr_gain', 10))
        self._gain_spin.valueChanged.connect(lambda v: self.fg.set_gain(v) if self.fg else None); row3.addWidget(self._gain_spin, 1); l.addLayout(row3)
        gb.setLayout(l); return gb

    def _build_scan(self):
        gb = Qt.QGroupBox("Band Scan"); l = Qt.QVBoxLayout()
        self._scan_btn = Qt.QPushButton("Scan Current Band")
        self._scan_btn.clicked.connect(self._on_scan_clicked); l.addWidget(self._scan_btn)
        self._scan_table = Qt.QTableWidget(0, 3); self._scan_table.setHorizontalHeaderLabels(["Freq (MHz)", "Power (dB)", "Tune"])
        self._scan_table.horizontalHeader().setStretchLastSection(True); self._scan_table.setMaximumHeight(150)
        self._scan_table.cellDoubleClicked.connect(self._on_scan_result_clicked); l.addWidget(self._scan_table)
        gb.setLayout(l); return gb

    def _build_decoder(self, state):
        gb = Qt.QGroupBox("Decoder"); l = Qt.QGridLayout()
        l.addWidget(Qt.QLabel("Mode:"), 0, 0)
        self._mode_combo = Qt.QComboBox(); self._mode_combo.addItems(CHANNEL_MODES); self._mode_combo.setCurrentText(state.get('chan_mode', 'BCCH'))
        self._mode_combo.currentTextChanged.connect(self._on_mode_changed); l.addWidget(self._mode_combo, 0, 1)
        
        l.addWidget(Qt.QLabel("Timeslot:"), 1, 0)
        self._ts_spin = Qt.QSpinBox(); self._ts_spin.setRange(0, 7)
        self._ts_spin.setValue(int(state.get('timeslot', 0)))
        self._ts_spin.valueChanged.connect(self._on_decoder_field_changed)
        l.addWidget(self._ts_spin, 1, 1)
        
        l.addWidget(Qt.QLabel("Subslot:"), 2, 0)
        self._ss_spin = Qt.QSpinBox(); self._ss_spin.setRange(-1, 7); self._ss_spin.setSpecialValueText("None")
        ss = state.get('subslot')
        self._ss_spin.setValue(int(ss) if ss is not None else -1)
        self._ss_spin.valueChanged.connect(self._on_decoder_field_changed)
        l.addWidget(self._ss_spin, 2, 1)
        
        self._apply_btn = Qt.QPushButton("Apply Changes"); self._apply_btn.clicked.connect(self._on_apply); l.addWidget(self._apply_btn, 3, 0, 1, 2)
        self._dec_status = Qt.QLabel(""); l.addWidget(self._dec_status, 4, 0, 1, 2)
        
        ts_l = Qt.QHBoxLayout(); ts_l.addWidget(Qt.QLabel("Activity:"))
        self._ts_bars = []
        for i in range(8):
            bar = Qt.QProgressBar(); bar.setRange(0, 100); bar.setValue(0); bar.setFormat(f"TS{i}"); bar.setOrientation(Qt.Qt.Vertical); bar.setFixedWidth(25); bar.setFixedHeight(60)
            self._ts_bars.append(bar); ts_l.addWidget(bar)
        l.addLayout(ts_l, 5, 0, 1, 2)
        gb.setLayout(l); return gb

    def _build_tch(self, state):
        gb = Qt.QGroupBox("TCH Options"); gb.setCheckable(True); gb.setChecked(False); l = Qt.QGridLayout()
        
        l.addWidget(Qt.QLabel("Codec:"), 0, 0)
        self._codec_combo = Qt.QComboBox(); self._codec_combo.addItems(list(TCH_CODECS.keys()))
        codec_val = state.get('speech_codec', 5)
        for k, v in TCH_CODECS.items():
            if v == codec_val: self._codec_combo.setCurrentText(k); break
        self._codec_combo.currentTextChanged.connect(self._on_decoder_field_changed)
        l.addWidget(self._codec_combo, 0, 1)
        
        l.addWidget(Qt.QLabel("Sub-channel:"), 1, 0)
        self._sub_ch_spin = Qt.QSpinBox(); self._sub_ch_spin.setRange(0, 1)
        self._sub_ch_spin.setValue(int(state.get('tch_h_channel', 0)))
        self._sub_ch_spin.valueChanged.connect(self._on_decoder_field_changed)
        l.addWidget(self._sub_ch_spin, 1, 1)
        
        l.addWidget(Qt.QLabel("Multi-rate:"), 2, 0)
        self._mr_edit = Qt.QLineEdit(); self._mr_edit.setText(str(state.get('multi_rate', "")))
        self._mr_edit.textChanged.connect(self._on_decoder_field_changed)
        l.addWidget(self._mr_edit, 2, 1)

        self._voice_boundary_chk = Qt.QCheckBox("Voice boundary detection")
        self._voice_boundary_chk.setChecked(state.get('enable_voice_boundary_detection', False))
        self._voice_boundary_chk.toggled.connect(self._on_decoder_field_changed)
        l.addWidget(self._voice_boundary_chk, 3, 0, 1, 2)

        self._audio_chk = Qt.QCheckBox("Auto-play Audio (sox)"); self._audio_chk.setChecked(True); l.addWidget(self._audio_chk, 4, 0, 1, 2)
        
        gb.toggled.connect(self._on_decoder_field_changed); gb.setLayout(l); return gb

    def _build_capture(self):
        gb = Qt.QGroupBox("Capture"); l = Qt.QVBoxLayout()
        self._record_btn = Qt.QPushButton("\u25cf Record to cfile..."); self._record_btn.setCheckable(True); self._record_btn.toggled.connect(self._on_record_toggled)
        l.addWidget(self._record_btn); gb.setLayout(l); return gb

    def _on_spectrum_double_click(self, event):
        if event.button() == Qt.Qt.LeftButton and self.fg:
            frac = event.x() / float(self._freq_sink_widget.width())
            lo, hi = self._current_freq_hz - self.fg.samp_rate/2, self._current_freq_hz + self.fg.samp_rate/2
            target = int(lo + frac * (hi - lo))
            target = int(round(target / BAND_STEP_HZ) * BAND_STEP_HZ)
            self._apply_freq(target, retune='now')

    def _on_scan_clicked(self):
        if not self.fg: return
        self._scan_btn.setEnabled(False); self._scan_btn.setText("Scanning...")
        Qt.QApplication.processEvents()
        results = self.fg.scan_band(self._band_low, self._band_high)
        self._scan_table.setRowCount(0)
        for freq, db in results:
            if db > -85:
                row = self._scan_table.rowCount(); self._scan_table.insertRow(row)
                self._scan_table.setItem(row, 0, QTableWidgetItem("%.3f" % (freq/1e6)))
                self._scan_table.setItem(row, 1, QTableWidgetItem("%.1f" % db))
                self._scan_table.setItem(row, 2, QTableWidgetItem(str(freq)))
        self._scan_btn.setText("Scan Current Band"); self._scan_btn.setEnabled(True)

    def _on_scan_result_clicked(self, row, col):
        freq_str = self._scan_table.item(row, 2).text()
        if freq_str: self._apply_freq(int(freq_str), retune='now')

    def _on_pause_toggled(self, paused):
        if paused:
            if self.fg: self.fg.stop()
            self._stop_audio()
            self._pause_btn.setText("\u25b6 Start"); self._state_label.setText("\u25cf Paused"); self._state_label.setStyleSheet("color: #c00; font-weight: bold;")
            self._set_decoder_controls_enabled(True); self._refresh_decoder_status()
        else:
            try:
                if self._is_decoder_dirty(): self._apply_changes()
                if self.fg and not self.fg.is_running: 
                    self.fg.start()
                    self.fg.set_center_freq(self._current_freq_hz)
            except Exception as e:
                self._pause_btn.blockSignals(True)
                self._pause_btn.setChecked(True)
                self._pause_btn.blockSignals(False)
                self._set_status("Error: %s" % e, 5000); return
            self._pause_btn.setText("\u23f8 Pause"); self._state_label.setText("\u25cf Running"); self._state_label.setStyleSheet("color: green; font-weight: bold;")
            self._set_decoder_controls_enabled(False); self._refresh_decoder_status()

    def _set_decoder_controls_enabled(self, en):
        self._mode_combo.setEnabled(en); self._ts_spin.setEnabled(en)
        self._ss_spin.setEnabled(en)
        self._samp_combo.setEnabled(en); self._sdr_combo.setEnabled(en)

    def _get_fg_sdr(self): return self.fg.sdr_args if self.fg and self.fg.sdr_args else "rtl=0"
    def _get_ui_sdr(self): return SDR_HARDWARE.get(self._sdr_combo.currentText(), "rtl=0")
    def _get_fg_samp(self): 
        try: return float(self.fg.samp_rate) if self.fg else 1e6
        except (TypeError, ValueError): return 1e6
    def _get_ui_samp(self):
        try: return float(self._samp_combo.currentText().split()[0]) * 1e6
        except (ValueError, IndexError): return self._get_fg_samp()

    def _is_decoder_dirty(self):
        if not self.fg: return False
        ui_mode = self._mode_combo.currentText()
        ui_ts = self._ts_spin.value()
        ss_val = self._ss_spin.value()
        ui_ss = ss_val if (ui_mode in ('BCCH_SDCCH4', 'SDCCH8') and ss_val >= 0) else None
        fg_ss = self.fg.subslot if self.fg.chan_mode in ('BCCH_SDCCH4', 'SDCCH8') else None
        
        if (ui_mode != self.fg.chan_mode or ui_ts != self.fg.timeslot or ui_ss != fg_ss): return True
        
        if TCH_CODECS[self._codec_combo.currentText()] != self.fg.speech_codec: return True
        if int(self._sub_ch_spin.value()) != self.fg.tch_h_channel: return True
        if str(self._mr_edit.text()) != str(self.fg.multi_rate): return True
        if bool(self._voice_boundary_chk.isChecked()) != self.fg.enable_voice_boundary_detection: return True

        if abs(self._get_ui_samp() - self._get_fg_samp()) > 1: return True
        if self._get_ui_sdr() != self._get_fg_sdr(): return True
        return False

    def _refresh_decoder_status(self):
        if not self.fg: self._dec_status.setText("Rebuilding...")
        elif not self._pause_btn.isChecked():
            self._dec_status.setText(f"Running: {self.fg.chan_mode}")
            self._dec_status.setStyleSheet("")
        elif self._is_decoder_dirty():
            self._dec_status.setText("Pending Changes (Apply or Start)")
            self._dec_status.setStyleSheet("color: #c60;")
        else:
            self._dec_status.setText(f"Paused: {self.fg.chan_mode}")
            self._dec_status.setStyleSheet("color: #666;")

    def _apply_changes(self):
        needs_restart = False
        if abs(self._get_ui_samp() - self._get_fg_samp()) > 1: needs_restart = True
        if self._get_ui_sdr() != self._get_fg_sdr(): needs_restart = True
        
        if needs_restart:
            self._rebuild_flowgraph()
            return

        ss_val = self._ss_spin.value()
        new_ss = ss_val if (self._mode_combo.currentText() in ('BCCH_SDCCH4', 'SDCCH8') and ss_val >= 0) else None
        
        self.fg.reconfigure(
            chan_mode=self._mode_combo.currentText(),
            timeslot=self._ts_spin.value(),
            subslot=new_ss,
            speech_codec=TCH_CODECS[self._codec_combo.currentText()],
            tch_h_channel=int(self._sub_ch_spin.value()),
            multi_rate=str(self._mr_edit.text()),
            enable_voice_boundary_detection=bool(self._voice_boundary_chk.isChecked())
        )
        self._refresh_decoder_status()

    def _rebuild_flowgraph(self):
        self._set_status("Rebuilding flowgraph...", 0)
        self._update_timer.stop()
        self._stop_audio()
        
        old_widget = self._freq_sink_widget
        if old_widget:
            self.left_panel_layout.removeWidget(old_widget)
            old_widget.deleteLater()
            self._freq_sink_widget = None
        
        old_fg = self.fg
        self.fg = None
        if old_fg:
            try:
                old_fg.stop()
                old_fg.wait()
            except Exception: pass
            del old_fg
        
        Qt.QApplication.processEvents()
        gc.collect() 
        
        time.sleep(1.0)
        
        from .flowgraph import GsmDecoder
        try:
            self.fg = GsmDecoder(
                timeslot=self._ts_spin.value(),
                subslot=self._ss_spin.value() if (self._mode_combo.currentText() in ('BCCH_SDCCH4', 'SDCCH8') and self._ss_spin.value() >= 0) else None,
                chan_mode=self._mode_combo.currentText(),
                fc=self._current_freq_hz,
                samp_rate=self._get_ui_samp(),
                sdr_args=self._get_ui_sdr(),
                sdr_gain=self._gain_spin.value(),
                speech_codec=TCH_CODECS[self._codec_combo.currentText()],
                tch_h_channel=int(self._sub_ch_spin.value()),
                multi_rate=str(self._mr_edit.text()),
                enable_voice_boundary_detection=bool(self._voice_boundary_chk.isChecked()),
                live_mode=True,
                use_gui=True
            )
        except Exception as e:
            self._set_status("Rebuild failed: %s" % e, 5000)
            raise e
        
        self._freq_sink_widget = _as_qwidget(self.fg.freq_sink)
        self._freq_sink_widget.mouseDoubleClickEvent = self._on_spectrum_double_click
        self.left_panel_layout.insertWidget(1, self._freq_sink_widget, 3)
        
        self._waterfall_widget._queue = self.fg.waterfall_queue
        
        self.fg.start()
        self.fg.set_center_freq(self._current_freq_hz)
        self._update_timer.start(100)
        self._refresh_decoder_status()
        self._set_status("Flowgraph rebuilt.", 3000)

    def _on_apply(self):
        if self._pause_btn.isChecked():
            try: self._apply_changes()
            except Exception as e: self._set_status("Apply failed: %s" % e, 5000)

    def _play_audio(self):
        if not self._audio_chk.isChecked() or not self.fg or not self.fg.actual_speech_file: return
        self._stop_audio()
        try:
            cmd = ["tail", "-f", "-c", "+0", self.fg.actual_speech_file]
            p1 = subprocess.Popen(cmd, stdout=subprocess.PIPE)
            p2 = subprocess.Popen(["play", "-t", "gsm", "-"], stdin=p1.stdout, stderr=subprocess.DEVNULL)
            self._audio_proc = (p1, p2)
        except Exception: pass

    def _stop_audio(self):
        if self._audio_proc:
            for p in self._audio_proc: p.terminate()
            self._audio_proc = None

    def _launch_wireshark(self):
        try: subprocess.Popen(["wireshark", "-k", "-i", "lo", "-f", "udp port 4729"], stderr=subprocess.DEVNULL)
        except Exception: self._set_status("Failed to launch Wireshark", 3000)

    def _on_tick(self):
        if not self.fg: return
        
        lvl = self.fg.get_probe_level()
        if lvl:
            db = 10.0 * math.log10(lvl) if lvl > 0 else -100.0
            self._s_meter.setValue(int(max(0, min(100, (db + 90) * 100 / 90)))); self._s_meter.setFormat("%.1f dB" % db)
        
        if self.fg.ts_counter:
            for i in range(8):
                c = self.fg.ts_counter.counts[i]
                self._ts_bars[i].setValue(min(100, int(c * 2)))
            self.fg.ts_counter.reset()

        q = self.fg.log_queue
        if q:
            new_msgs = False
            lines_to_append = []
            search = self._search_edit.text().lower()
            ts_f = self._ts_filter.currentText()

            for _ in range(500): # Drain up to 500 per tick to handle bursts
                try: 
                    msg = q.popleft()
                    self._log_history.append(msg)
                    new_msgs = True
                    
                    # Filter immediately
                    match = True
                    if ts_f != "All TS" and str(msg['ts_val']) != ts_f: match = False
                    if search and search not in msg['text'].lower(): match = False
                    
                    if match:
                        lines_to_append.append(msg['text'])
                except IndexError: break
                
            if new_msgs: 
                if len(self._log_history) > LOG_QUEUE_MAXLEN:
                    dropped = len(self._log_history) - LOG_QUEUE_MAXLEN
                    self._log_history = self._log_history[-LOG_QUEUE_MAXLEN:]
                    self.fg.log_dropped[0] += dropped
                    self._log_dropped_label.setText(f"({self.fg.log_dropped[0]} dropped)")

                if lines_to_append:
                    self._log_panel.appendPlainText("\n".join(lines_to_append))
                    sb = self._log_panel.verticalScrollBar()
                    sb.setValue(sb.maximum())

    def _rebuild_log(self):
        # Only called when search/filter changes.
        search = self._search_edit.text().lower()
        ts_f = self._ts_filter.currentText()
        out = []
        for m in self._log_history:
            if ts_f != "All TS" and str(m['ts_val']) != ts_f: continue
            if search and search not in m['text'].lower(): continue
            out.append(m['text'])
        
        self._log_panel.setPlainText("\n".join(out))
        sb = self._log_panel.verticalScrollBar()
        sb.setValue(sb.maximum())

    def _clear_log(self):
        self._log_history.clear(); self._log_panel.clear()

    def _apply_freq(self, f, retune='scheduled'):
        self._current_freq_hz = f
        self._freq_spin.blockSignals(True); self._freq_spin.setValue(f/1e6); self._freq_spin.blockSignals(False)
        self._freq_big_label.setText(f"{f/1e6:.3f} MHz")
        if retune == 'now': self._do_retune()
        elif retune == 'scheduled': self._retune_timer.start(RETUNE_DEBOUNCE_MS)

    def _do_retune(self):
        if self.fg: self.fg.set_center_freq(self._current_freq_hz)
        if self.fg: self._waterfall_widget.set_frequency_range(self._current_freq_hz - self.fg.samp_rate/2, self._current_freq_hz + self.fg.samp_rate/2)

    def _do_retune_now(self): self._retune_timer.stop(); self._do_retune()
    def _on_band_slider(self, v): self._apply_freq(self._band_low + v * BAND_STEP_HZ)
    def _on_freq_spin(self, v): self._apply_freq(int(v * 1e6))
    def _on_arfcn_changed(self, v):
        try: self._apply_freq(int(_gsm.arfcn.arfcn2downlink(v)))
        except Exception: pass
    def _on_preset_changed(self, label):
        lo, hi = BAND_PRESETS[label]; self._band_low, self._band_high = lo, hi
        self._band_steps = (hi - lo) // BAND_STEP_HZ
        self._band_slider.blockSignals(True); self._band_slider.setMaximum(self._band_steps); self._band_slider.blockSignals(False)
        self._apply_freq((lo + hi)//2, retune='now')
    
    def _on_mode_changed(self, mode): self._on_decoder_field_changed()
    def _on_decoder_field_changed(self): self._refresh_decoder_status()
    
    def _on_record_toggled(self, checked):
        if not self.fg: return
        if checked:
            name = timestamped_path("gsm_capture.cfile"); self.fg.start_recording(name); self._record_btn.setText("\u25a0 Stop recording")
        else: self.fg.stop_recording(); self._record_btn.setText("\u25cf Record to cfile...")

    def _set_status(self, text, msec=3000):
        self._status_bar.setText(text); self._status_timer.stop()
        if msec > 0: self._status_timer.start(msec)

    def _install_shortcuts(self):
        def _mk(seq, cb):
            sc = QShortcut(QKeySequence(seq), self); sc.setContext(Qt.Qt.ApplicationShortcut); sc.activated.connect(cb)
        _mk("Ctrl+P", lambda: self._pause_btn.click())
        _mk("Ctrl+R", self._on_apply)
        _mk("Ctrl+L", self._clear_log)
        _mk("Ctrl+E", lambda: self._record_btn.click())
    
    def closeEvent(self, event):
        self._tshark_proc.kill()
        self._tshark_proc.waitForFinished(500)
        save_session({'fc': self._current_freq_hz, 'chan_mode': self._mode_combo.currentText(), 'timeslot': self._ts_spin.value()})
        self._stop_audio(); super().closeEvent(event)