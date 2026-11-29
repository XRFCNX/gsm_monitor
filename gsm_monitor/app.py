"""Orchestration: QApplication lifecycle."""
import sys
from PyQt5 import Qt
from .flowgraph import GsmDecoder
from .gui import MonitorWindow

class App:
    def __init__(self, options):
        self.options = options
        try: samp = float(options.samp_rate)
        except (TypeError, ValueError): samp = 1e6
            
        self.state = {
            'chan_mode': options.chan_mode, 'timeslot': options.timeslot, 'subslot': options.subslot,
            'fc': options.fc, 'sdr_gain': options.sdr_gain, 'ppm': options.ppm,
            'samp_rate': samp, 'sdr_args': options.sdr_args if options.sdr_args else "rtl=0",
            # Include TCH Options in state so GUI is initialized correctly
            'speech_codec': options.speech_codec, 'tch_h_channel': options.tch_h_channel,
            'multi_rate': options.multi_rate, 'enable_voice_boundary_detection': options.enable_voice_boundary_detection,
        }

    def run(self):
        qapp = Qt.QApplication.instance()
        if qapp is None: qapp = Qt.QApplication([sys.argv[0]])

        tb = GsmDecoder(
            timeslot=self.state['timeslot'], subslot=self.state['subslot'], chan_mode=self.state['chan_mode'],
            burst_file=self.options.burst_file, cfile=self.options.cfile, fc=self.state['fc'],
            samp_rate=self.state['samp_rate'], a5=self.options.a5, a5_kc=self.options.kc if self.options.kc else [],
            speech_file=self.options.speech_output_file, speech_codec=self.state['speech_codec'],
            enable_voice_boundary_detection=self.state['enable_voice_boundary_detection'],
            tch_h_channel=self.state['tch_h_channel'], multi_rate=self.state['multi_rate'],
            verbose=self.options.verbose, print_bursts=self.options.print_bursts, ppm=self.state['ppm'],
            live_mode=self.options.live, sdr_args=self.state['sdr_args'], sdr_gain=self.state['sdr_gain'],
            udp_host=self.options.udp_host, udp_port=self.options.udp_port, use_gui=self.options.use_gui,
        )

        window = None
        if self.options.use_gui: window = MonitorWindow(tb, self.state, qapp, self.options)

        tb.start()
        try:
            if window is not None: qapp.exec_()
            else: tb.wait()
        except KeyboardInterrupt: pass
        finally:
            tb.stop()
            tb.wait()
            print("Decoder stopped.")