"""GSM decoder flowgraph."""
import collections, gc, sys, time
import numpy as np
import pmt
from gnuradio import pdu, blocks, network, gr, gsm, analog
from .blocks import QtMessageLog, FftRowProducer, TimeslotCounter
from .utils import timestamped_path

try: _pdu_to_tagged_stream = pdu.pdu_to_tagged_stream
except (AttributeError, ImportError): _pdu_to_tagged_stream = None
try: import osmosdr; HAS_OSMOSDR = True
except ImportError: HAS_OSMOSDR = False
try: from gnuradio import qtgui, fft; HAS_QTGUI = True
except ImportError: HAS_QTGUI = False

# Removed 'ts_counter' from this list! It must persist.
_TIER2_ATTRS = ('timeslot_filter', 'subslot_filter', 'bcch_demapper', 'bcch_sdcch4_demapper',
    'sdcch8_demapper', 'tch_f_demapper', 'tch_h_demapper', 'tch_f_decoder', 'tch_h_decoder',
    'tch_f_pdu_to_tagged_stream', 'tch_f_file_sink')

class GsmDecoder(gr.top_block):
    def __init__(self, timeslot=0, subslot=None, chan_mode='BCCH', burst_file=None, cfile=None,
                 fc=None, samp_rate=2e6, a5=1, a5_kc=None, speech_file=None, speech_codec=5,
                 enable_voice_boundary_detection=False, tch_h_channel=0, multi_rate=0,
                 verbose=False, print_bursts=False, ppm=0, live_mode=False, sdr_args="rtl=0",
                 sdr_gain=0, udp_host="127.0.0.1", udp_port=4729, use_gui=False):

        gr.top_block.__init__(self, "Gr-gsm Decode/Monitor")
        self.timeslot, self.subslot, self.chan_mode = timeslot, subslot, chan_mode
        self.burst_file, self.cfile, self.fc = burst_file, cfile, fc
        
        try: self.samp_rate = float(samp_rate)
        except (TypeError, ValueError): self.samp_rate = 2e6
        
        self.a5, self.kc = a5, (list(a5_kc) if a5_kc else [0x00]*8)
        if len(self.kc) < 8: self.kc = [0x00]*8
        self.speech_file, self.speech_codec = speech_file, speech_codec
        self.enable_voice_boundary_detection = enable_voice_boundary_detection
        self.tch_h_channel, self.multi_rate = tch_h_channel, multi_rate
        self.verbose, self.print_bursts, self.ppm = verbose, print_bursts, ppm
        self.live_mode, self.sdr_gain = live_mode, sdr_gain
        self.sdr_args = sdr_args if sdr_args else "rtl=0"
        self.udp_host, self.udp_port, self.use_gui = udp_host, str(udp_port), use_gui

        self._current_fc = fc
        self.actual_speech_file = None
        self._record_sink = None
        self._running = False
        self._chain_blocks, self._chain_msg_conns, self._chain_stream_conns = [], [], []

        self.log_queue, self.log_dropped, self.ts_counter, self._msg_log = None, None, None, None
        if self.use_gui:
            self.log_queue = collections.deque()
            self.log_dropped = [0]
            self.ts_counter = TimeslotCounter()
            self._msg_log = QtMessageLog(self.log_queue, self.log_dropped)

        self._init_tier1()
        self._setup_chain()

    def start(self): super().start(); self._running = True
    def stop(self):
        if self._running: super().stop(); self._running = False

    @property
    def is_running(self):
        return self._running

    def _init_tier1(self):
        self.osmosdr_source = self.file_source = self.burst_file_source = self.receiver = None
        self.freq_sink = self.waterfall_sink = self.probe = None
        self.waterfall_queue = collections.deque(maxlen=500) if self.use_gui else None

        if self.burst_file: self.burst_file_source = gsm.burst_file_source(self.burst_file)
        elif self.cfile:
            self.file_source = blocks.file_source(gr.sizeof_gr_complex * 1, self.cfile, False)
            self.receiver = gsm.receiver(4, ([0]), ([]))
            self.input_adapter = gsm.gsm_input(ppm=self.ppm, osr=4, fc=self.fc, samp_rate_in=self.samp_rate) if self.fc else gsm.gsm_input(ppm=self.ppm, osr=4, samp_rate_in=self.samp_rate)
            if self.fc: self.offset_control = gsm.clock_offset_control(self.fc, self.samp_rate)
        elif self.live_mode:
            if not HAS_OSMOSDR: raise RuntimeError("Live mode requires gr-osmosdr")
            self.osmosdr_source = osmosdr.source(args=self.sdr_args)
            self.osmosdr_source.set_sample_rate(self.samp_rate)
            self.osmosdr_source.set_center_freq(self.fc, 0)
            self.osmosdr_source.set_freq_corr(self.ppm, 0)
            self.osmosdr_source.set_gain_mode(True if self.sdr_gain == 0 else False, 0)
            if self.sdr_gain > 0: self.osmosdr_source.set_gain(float(self.sdr_gain), 0)
            self.receiver = gsm.receiver(4, ([0]), ([]))
            self.input_adapter = gsm.gsm_input(ppm=self.ppm, osr=4, fc=self.fc, samp_rate_in=self.samp_rate)
            self.offset_control = gsm.clock_offset_control(self.fc, self.samp_rate)

        if self.use_gui and self.osmosdr_source is not None: self._setup_visual_blocks()

        self.dummy_burst_filter = gsm.dummy_burst_filter()
        self.cch_decoder = gsm.control_channels_decoder()
        if self.kc != [0x00]*8:
            self.decryption = gsm.decryption(self.kc, self.a5)
            self.cch_decoder_decrypted = gsm.control_channels_decoder()
            self.decryption_tch_sacch = gsm.decryption(self.kc, self.a5)

        self.socket_pdu = network.socket_pdu("UDP_CLIENT", self.udp_host, self.udp_port, 10000)
        if self.verbose: self.message_printer = gsm.message_printer(pmt.intern(""), True, True, False)
        if self.print_bursts: self.bursts_printer = gsm.bursts_printer(pmt.intern(""), True, True, True, True)

        if self.cfile:
            self.connect((self.file_source, 0), (self.input_adapter, 0))
            self.connect((self.input_adapter, 0), (self.receiver, 0))
            if self.fc:
                self.msg_connect(self.offset_control, "ctrl", self.input_adapter, "ctrl_in")
                self.msg_connect(self.receiver, "measurements", self.offset_control, "measurements")
        elif self.live_mode:
            self.connect((self.osmosdr_source, 0), (self.input_adapter, 0))
            self.connect((self.input_adapter, 0), (self.receiver, 0))
            self.msg_connect(self.offset_control, "ctrl", self.input_adapter, "ctrl_in")
            self.msg_connect(self.receiver, "measurements", self.offset_control, "measurements")

        if self.burst_file: self.msg_connect(self.burst_file_source, "out", self.dummy_burst_filter, "in")
        elif self.cfile or self.live_mode: self.msg_connect(self.receiver, "C0", self.dummy_burst_filter, "in")

        # ts_counter connection is made ONCE and persists
        if self.use_gui: self.msg_connect(self.dummy_burst_filter, "out", self.ts_counter, "in")

    def _setup_visual_blocks(self):
        self.freq_sink = qtgui.freq_sink_c(1024, fft.window.WIN_BLACKMAN_hARRIS, float(self.fc) if self.fc else 0.0, self.samp_rate, "GSM Spectrum", 1)
        self.freq_sink.set_update_time(0.1); self.freq_sink.set_y_axis(-140, 10)
        self.freq_sink.enable_grid(True); self.freq_sink.set_y_label('Relative Gain', 'dB')
        if self.fc: self.freq_sink.set_frequency_range(self.fc - self.samp_rate/2, self.fc + self.samp_rate/2)
        self.connect((self.osmosdr_source, 0), (self.freq_sink, 0))
        if self.waterfall_queue is not None:
            self.waterfall_sink = FftRowProducer(1024, self.waterfall_queue)
            self.connect((self.osmosdr_source, 0), (self.waterfall_sink, 0))
        self.probe = analog.probe_avg_mag_sqrd_c(-100, 0.01)
        self.connect((self.osmosdr_source, 0), (self.probe, 0))

    def _cmsg(self, src, sp, dst, dp): self.msg_connect(src, sp, dst, dp); self._chain_msg_conns.append((src, sp, dst, dp))
    def _cs(self, src, sp, dst, dp): self.connect((src, sp), (dst, dp)); self._chain_stream_conns.append((src, sp, dst, dp))

    def _setup_chain(self):
        self.timeslot_filter = gsm.burst_timeslot_filter(self.timeslot)
        self._chain_blocks.append(self.timeslot_filter)
        self._cmsg(self.dummy_burst_filter, "out", self.timeslot_filter, "in")
        if self.print_bursts: self._cmsg(self.timeslot_filter, "out", self.bursts_printer, 'bursts')

        self.subslot_filter = None
        if self.chan_mode == 'BCCH_SDCCH4' and self.subslot is not None:
            self.subslot_filter = gsm.burst_sdcch_subslot_filter(gsm.SS_FILTER_SDCCH4, self.subslot)
            self._chain_blocks.append(self.subslot_filter); self._cmsg(self.timeslot_filter, "out", self.subslot_filter, "in")
        elif self.chan_mode == 'SDCCH8' and self.subslot is not None:
            self.subslot_filter = gsm.burst_sdcch_subslot_filter(gsm.SS_FILTER_SDCCH8, self.subslot)
            self._chain_blocks.append(self.subslot_filter); self._cmsg(self.timeslot_filter, "out", self.subslot_filter, "in")

        if self.chan_mode == 'BCCH': self._setup_bcch()
        elif self.chan_mode == 'BCCH_SDCCH4': self._setup_bcch_sdcch4()
        elif self.chan_mode == 'SDCCH8': self._setup_sdcch8()
        elif self.chan_mode == 'TCHF': self._setup_tchf()
        elif self.chan_mode == 'TCHH': self._setup_tchh()

    def _setup_bcch(self):
        self.bcch_demapper = gsm.gsm_bcch_ccch_demapper(self.timeslot); self._chain_blocks.append(self.bcch_demapper)
        src = self.subslot_filter if self.subslot_filter else self.timeslot_filter
        self._cmsg(src, "out", self.bcch_demapper, "bursts"); self._cmsg(self.bcch_demapper, "bursts", self.cch_decoder, "bursts")
        self._cmsg(self.cch_decoder, "msgs", self.socket_pdu, "pdus")
        if self._msg_log: self._cmsg(self.cch_decoder, "msgs", self._msg_log, "msgs")
        if self.verbose: self._cmsg(self.cch_decoder, "msgs", self.message_printer, "msgs")

    def _setup_bcch_sdcch4(self):
        self.bcch_sdcch4_demapper = gsm.gsm_bcch_ccch_sdcch4_demapper(self.timeslot); self._chain_blocks.append(self.bcch_sdcch4_demapper)
        src = self.subslot_filter if self.subslot_filter else self.timeslot_filter
        self._cmsg(src, "out", self.bcch_sdcch4_demapper, "bursts")
        if self.kc != [0x00]*8:
            self._cmsg(self.bcch_sdcch4_demapper, "bursts", self.decryption, "bursts")
            self._cmsg(self.decryption, "bursts", self.cch_decoder_decrypted, "bursts")
            self._cmsg(self.cch_decoder_decrypted, "msgs", self.socket_pdu, "pdus")
            if self._msg_log: self._cmsg(self.cch_decoder_decrypted, "msgs", self._msg_log, "msgs")
            if self.verbose: self._cmsg(self.cch_decoder_decrypted, "msgs", self.message_printer, "msgs")
        self._cmsg(self.bcch_sdcch4_demapper, "bursts", self.cch_decoder, "bursts"); self._cmsg(self.cch_decoder, "msgs", self.socket_pdu, "pdus")
        if self._msg_log: self._cmsg(self.cch_decoder, "msgs", self._msg_log, "msgs")
        if self.verbose: self._cmsg(self.cch_decoder, "msgs", self.message_printer, "msgs")

    def _setup_sdcch8(self):
        self.sdcch8_demapper = gsm.gsm_sdcch8_demapper(self.timeslot); self._chain_blocks.append(self.sdcch8_demapper)
        src = self.subslot_filter if self.subslot_filter else self.timeslot_filter
        self._cmsg(src, "out", self.sdcch8_demapper, "bursts")
        if self.kc != [0x00]*8:
            self._cmsg(self.sdcch8_demapper, "bursts", self.decryption, "bursts")
            self._cmsg(self.decryption, "bursts", self.cch_decoder_decrypted, "bursts")
            self._cmsg(self.cch_decoder_decrypted, "msgs", self.socket_pdu, "pdus")
            if self._msg_log: self._cmsg(self.cch_decoder_decrypted, "msgs", self._msg_log, "msgs")
            if self.verbose: self._cmsg(self.cch_decoder_decrypted, "msgs", self.message_printer, "msgs")
        self._cmsg(self.sdcch8_demapper, "bursts", self.cch_decoder, "bursts"); self._cmsg(self.cch_decoder, "msgs", self.socket_pdu, "pdus")
        if self._msg_log: self._cmsg(self.cch_decoder, "msgs", self._msg_log, "msgs")
        if self.verbose: self._cmsg(self.cch_decoder, "msgs", self.message_printer, "msgs")

    def _setup_tchf(self):
        self.tch_f_demapper = gsm.tch_f_chans_demapper(self.timeslot); self._chain_blocks.append(self.tch_f_demapper)
        self.tch_f_decoder = gsm.tch_f_decoder(self.speech_codec, self.enable_voice_boundary_detection); self._chain_blocks.append(self.tch_f_decoder)
        self.tch_f_pdu_to_tagged_stream = _pdu_to_tagged_stream(gr.types.byte_t, "packet_len"); self._chain_blocks.append(self.tch_f_pdu_to_tagged_stream)
        self.actual_speech_file = timestamped_path(self.speech_file)
        self.tch_f_file_sink = blocks.file_sink(gr.sizeof_char * 1, self.actual_speech_file, False); self._chain_blocks.append(self.tch_f_file_sink)
        self._cmsg(self.timeslot_filter, "out", self.tch_f_demapper, "bursts")
        if self.kc != [0x00]*8:
            self._cmsg(self.tch_f_demapper, "acch_bursts", self.decryption_tch_sacch, "bursts")
            self._cmsg(self.tch_f_demapper, "tch_bursts", self.decryption, "bursts")
            self._cmsg(self.decryption_tch_sacch, "bursts", self.cch_decoder, "bursts")
            self._cmsg(self.decryption, "bursts", self.tch_f_decoder, "bursts")
        else:
            self._cmsg(self.tch_f_demapper, "acch_bursts", self.cch_decoder, "bursts")
            self._cmsg(self.tch_f_demapper, "tch_bursts", self.tch_f_decoder, "bursts")
        self._cmsg(self.tch_f_decoder, "msgs", self.socket_pdu, "pdus"); self._cmsg(self.cch_decoder, "msgs", self.socket_pdu, "pdus")
        if self._msg_log: self._cmsg(self.tch_f_decoder, "msgs", self._msg_log, "msgs"); self._cmsg(self.cch_decoder, "msgs", self._msg_log, "msgs")
        self._cmsg(self.tch_f_decoder, "voice", self.tch_f_pdu_to_tagged_stream, "pdus")
        self._cs(self.tch_f_pdu_to_tagged_stream, 0, self.tch_f_file_sink, 0)
        if self.verbose: self._cmsg(self.tch_f_decoder, "msgs", self.message_printer, "msgs"); self._cmsg(self.cch_decoder, "msgs", self.message_printer, "msgs")

    def _setup_tchh(self):
        self.tch_h_demapper = gsm.tch_h_chans_demapper(self.timeslot, self.tch_h_channel); self._chain_blocks.append(self.tch_h_demapper)
        self.tch_h_decoder = gsm.tch_h_decoder(self.tch_h_channel, self.multi_rate, self.enable_voice_boundary_detection); self._chain_blocks.append(self.tch_h_decoder)
        self.tch_f_pdu_to_tagged_stream = _pdu_to_tagged_stream(gr.types.byte_t, "packet_len"); self._chain_blocks.append(self.tch_f_pdu_to_tagged_stream)
        self.actual_speech_file = timestamped_path(self.speech_file)
        self.tch_f_file_sink = blocks.file_sink(gr.sizeof_char * 1, self.actual_speech_file, False); self._chain_blocks.append(self.tch_f_file_sink)
        self._cmsg(self.timeslot_filter, "out", self.tch_h_demapper, "bursts")
        if self.kc != [0x00]*8:
            self._cmsg(self.tch_h_demapper, "acch_bursts", self.decryption_tch_sacch, "bursts")
            self._cmsg(self.tch_h_demapper, "tch_bursts", self.decryption, "bursts")
            self._cmsg(self.decryption_tch_sacch, "bursts", self.cch_decoder, "bursts")
            self._cmsg(self.decryption, "bursts", self.tch_h_decoder, "bursts")
        else:
            self._cmsg(self.tch_h_demapper, "acch_bursts", self.cch_decoder, "bursts")
            self._cmsg(self.tch_h_demapper, "tch_bursts", self.tch_h_decoder, "bursts")
        self._cmsg(self.tch_h_decoder, "msgs", self.socket_pdu, "pdus"); self._cmsg(self.cch_decoder, "msgs", self.socket_pdu, "pdus")
        if self._msg_log: self._cmsg(self.tch_h_decoder, "msgs", self._msg_log, "msgs"); self._cmsg(self.cch_decoder, "msgs", self._msg_log, "msgs")
        self._cmsg(self.tch_h_decoder, "voice", self.tch_f_pdu_to_tagged_stream, "pdus")
        self._cs(self.tch_f_pdu_to_tagged_stream, 0, self.tch_f_file_sink, 0)
        if self.verbose: self._cmsg(self.tch_h_decoder, "msgs", self.message_printer, "msgs"); self._cmsg(self.cch_decoder, "msgs", self.message_printer, "msgs")

    def _teardown_chain(self):
        for c in reversed(self._chain_msg_conns):
            try: self.msg_disconnect(c[0], c[1], c[2], c[3])
            except Exception: pass
        for c in reversed(self._chain_stream_conns):
            try: self.disconnect((c[0], c[1]), (c[2], c[3]))
            except Exception: pass
        self._chain_msg_conns.clear(); self._chain_stream_conns.clear()
        for attr in _TIER2_ATTRS:
            if hasattr(self, attr): setattr(self, attr, None)
        self._chain_blocks.clear(); gc.collect()

    def reconfigure(self, **kwargs):
        new_mode = kwargs.get('chan_mode', self.chan_mode); new_ts = kwargs.get('timeslot', self.timeslot)
        new_ss = kwargs.get('subslot', self.subslot); new_codec = kwargs.get('speech_codec', self.speech_codec)
        new_ch = kwargs.get('tch_h_channel', self.tch_h_channel); new_mr = kwargs.get('multi_rate', self.multi_rate)
        new_vb = kwargs.get('enable_voice_boundary_detection', self.enable_voice_boundary_detection)

        if (new_mode, new_ts, new_ss, new_codec, new_ch, new_mr, new_vb) == (self.chan_mode, self.timeslot, self.subslot, self.speech_codec, self.tch_h_channel, self.multi_rate, self.enable_voice_boundary_detection): return

        was_running = self._running
        if was_running: self.stop()
        self._teardown_chain()
        self.chan_mode, self.timeslot, self.subslot, self.speech_codec, self.tch_h_channel, self.multi_rate, self.enable_voice_boundary_detection = new_mode, new_ts, new_ss, new_codec, new_ch, new_mr, new_vb
        self._setup_chain()
        if was_running: self.start()

    def scan_band(self, start_hz, end_hz, step_hz=200_000, dwell_ms=30):
        if self.osmosdr_source is None: return []
        was_running = self._running
        if was_running: self.stop()
        results = []
        orig_fc = getattr(self, '_current_fc', self.fc)
        for f in range(int(start_hz), int(end_hz), int(step_hz)):
            self.osmosdr_source.set_center_freq(float(f), 0)
            time.sleep(dwell_ms / 1000.0)
            level = self.probe.level() if self.probe else 1e-10
            db = 10.0 * np.log10(level) if level > 0 else -100.0
            results.append((f, db))
        self.osmosdr_source.set_center_freq(float(orig_fc), 0)
        if was_running: self.start()
        return results

    def set_center_freq(self, hz):
        self._current_fc = hz
        if self.osmosdr_source:
            try: self.osmosdr_source.set_center_freq(float(hz), 0)
            except Exception: pass
        if self.freq_sink:
            try: self.freq_sink.set_frequency_range(hz - self.samp_rate/2, hz + self.samp_rate/2)
            except AttributeError: pass

    def set_gain(self, db):
        if not self.osmosdr_source: return
        if db == 0: self.osmosdr_source.set_gain_mode(True, 0)
        else: self.osmosdr_source.set_gain_mode(False, 0); self.osmosdr_source.set_gain(float(db), 0)

    def set_ppm(self, ppm):
        if self.osmosdr_source: self.osmosdr_source.set_freq_corr(float(ppm), 0)
    
    def get_probe_level(self):
        try: return self.probe.level() if self.probe else None
        except Exception: return None

    def start_recording(self, path):
        if not self.osmosdr_source: return
        self.lock()
        self._record_sink = blocks.file_sink(gr.sizeof_gr_complex * 1, path, False)
        self.connect((self.osmosdr_source, 0), (self._record_sink, 0))
        self.unlock()

    def stop_recording(self):
        self.lock()
        if self._record_sink:
            try: self.disconnect((self.osmosdr_source, 0), (self._record_sink, 0))
            except Exception: pass
            self._record_sink = None
        self.unlock()