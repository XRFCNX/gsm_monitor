"""Custom GNU Radio blocks."""
import numpy as np
import pmt
from gnuradio import gr
from .utils import format_log_message

class QtMessageLog(gr.basic_block):
    def __init__(self, queue, drop_counter):
        gr.basic_block.__init__(self, name="QtMessageLog", in_sig=None, out_sig=None)
        self._queue = queue
        self._drop_counter = drop_counter
        self.message_port_register_in(pmt.intern("msgs"))
        self.set_msg_handler(pmt.intern("msgs"), self._handle)

    def _handle(self, msg):
        try:
            self._queue.append(format_log_message(msg))
        except Exception: pass

class FftRowProducer(gr.sync_block):
    def __init__(self, fft_size, row_queue):
        gr.sync_block.__init__(self, name="FftRowProducer", in_sig=[np.complex64], out_sig=None)
        self._fft_size = fft_size
        self._queue = row_queue
        self._buf = np.zeros(fft_size, dtype=np.complex64)
        self._fill = 0
        self._window = np.blackman(fft_size).astype(np.float32)

    def work(self, input_items, output_items):
        x = input_items[0]
        n = len(x)
        i = 0
        while i < n:
            take = min(self._fft_size - self._fill, n - i)
            self._buf[self._fill:self._fill + take] = x[i:i + take]
            self._fill += take
            i += take
            if self._fill >= self._fft_size:
                windowed = self._buf * self._window
                spectrum = np.fft.fftshift(np.fft.fft(windowed))
                mag = 20.0 * np.log10(np.abs(spectrum) / self._fft_size + 1e-12)
                try: self._queue.append(mag.astype(np.float32))
                except Exception: pass
                self._fill = 0
        return n

class TimeslotCounter(gr.basic_block):
    def __init__(self):
        gr.basic_block.__init__(self, name="TimeslotCounter", in_sig=None, out_sig=None)
        self.counts = [0] * 8
        self.message_port_register_in(pmt.intern("in"))
        self.set_msg_handler(pmt.intern("in"), self._handle)

    def _handle(self, msg):
        try:
            if pmt.is_pair(msg):
                meta = pmt.car(msg)
                ts = pmt.dict_ref(meta, pmt.intern("timeslot"), pmt.PMT_NIL)
                if pmt.is_null(ts):
                    ts = pmt.dict_ref(meta, pmt.intern("ts"), pmt.PMT_NIL)
                
                if not pmt.is_null(ts):
                    # Strictly cast to int to avoid silent failures
                    ts_val = int(pmt.to_python(ts))
                    if 0 <= ts_val <= 7:
                        self.counts[ts_val] += 1
        except Exception:
            pass

    def reset(self):
        for i in range(8): self.counts[i] = 0