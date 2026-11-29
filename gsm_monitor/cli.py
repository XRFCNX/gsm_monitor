"""Command-line parsing and validation."""
import collections
import sys
from gnuradio import eng_notation
from gnuradio import gsm
from gnuradio.eng_option import eng_option
from optparse import OptionParser, OptionGroup
from .constants import CHANNEL_MODES
from .app import App

try: import osmosdr; HAS_OSMOSDR = True
except ImportError: HAS_OSMOSDR = False
try: from PyQt5 import Qt; from gnuradio import qtgui; HAS_QT = True
except ImportError: HAS_QT = False

def _build_tch_codecs():
    return collections.OrderedDict([
        ('FR', gsm.TCH_FS), ('EFR', gsm.TCH_EFR), ('AMR12.2', gsm.TCH_AFS12_2),
        ('AMR10.2', gsm.TCH_AFS10_2), ('AMR7.95', gsm.TCH_AFS7_95), ('AMR7.4', gsm.TCH_AFS7_4),
        ('AMR6.7', gsm.TCH_AFS6_7), ('AMR5.9', gsm.TCH_AFS5_9), ('AMR5.15', gsm.TCH_AFS5_15),
        ('AMR4.75', gsm.TCH_AFS4_75),
    ])

def _kc_callback(option, opt_str, value, parser):
    kc = []
    if ',' in value:
        for s in value.split(','):
            v = int(s, 16)
            if v < 0 or v > 255: parser.error("Invalid Kc %s" % s)
            kc.append(v)
        if len(kc) != 8: parser.error("Invalid Kc length")
    elif len(value) == 16:
        for i in range(8):
            s = value[2 * i: 2 * i + 2]
            v = int(s, 16)
            if v < 0 or v > 255: parser.error("Invalid Kc %s" % s)
            kc.append(v)
    else: parser.error("Invalid Kc format")
    setattr(parser.values, option.dest, kc)

def _build_parser(tch_codecs):
    parser = OptionParser(option_class=eng_option, usage="%prog [options]")
    parser.add_option("-m", "--mode", dest="chan_mode", default='BCCH', type='choice', choices=CHANNEL_MODES, help="Channel mode [default=BCCH]")
    parser.add_option("-t", "--timeslot", dest="timeslot", type="intx", default=0, help="Timeslot to decode [default=0]")
    parser.add_option("-u", "--subslot", dest="subslot", type="intx", help="Subslot (BCCH_SDCCH4 / SDCCH8 only)")
    parser.add_option("-v", "--verbose", action="store_true", help="Print decoded messages to stdout")
    parser.add_option("-p", "--print-bursts", action="store_true", help="Print raw bursts to stdout")

    src = OptionGroup(parser, 'Input Source (choose one)', 'Exactly one of --burst-file, --cfile, or --live.')
    src.add_option("-b", "--burst-file", dest="burst_file", help="Input file (raw bursts)")
    src.add_option("-c", "--cfile", dest="cfile", help="Input file (complex baseband cfile)")
    src.add_option("-l", "--live", dest="live", action="store_true", default=False, help="Live SDR mode (requires --fc or --arfcn)")
    parser.add_option_group(src)

    rf = OptionGroup(parser, 'RF / Sample Rate Options')
    rf.add_option("-f", "--fc", dest="fc", type="eng_float", default=935.0e6, help="Center frequency in Hz [default=935.0e6]")
    rf.add_option("-a", "--arfcn", dest="arfcn", type="intx", help="Set frequency by ARFCN (PCS1900: add 0x8000)")
    rf.add_option("-s", "--samp-rate", dest="samp_rate", type="eng_float", default=eng_notation.num_to_str(1e6), help="Sample rate [default=1e6]")
    rf.add_option("--ppm", dest="ppm", type="float", default=0, help="Frequency correction in ppm [default=0]")
    parser.add_option_group(rf)

    live = OptionGroup(parser, 'Live SDR Options')
    live.add_option("--sdr-args", dest="sdr_args", default="", help="osmosdr device args, e.g. 'rtl=0'")
    live.add_option("--sdr-gain", dest="sdr_gain", type="float", default=10, help="Tuner gain in dB [default=10]")
    live.add_option("--gui", dest="use_gui", action="store_true", default=False, help="Show Qt GUI")
    parser.add_option_group(live)

    dec = OptionGroup(parser, 'Decryption Options')
    dec.add_option("-e", "--a5", dest="a5", type="intx", default=1, help="A5 version (1-3) [default=1]")
    dec.add_option("-k", "--kc", action="callback", callback=_kc_callback, type="string", dest="kc", default=[], help="Kc: '0x..,0x..,...' or 16 hex chars")
    parser.add_option_group(dec)

    tch = OptionGroup(parser, 'TCH Options')
    tch.add_option("-d", "--speech-codec", dest="speech_codec", default='FR', type='choice', choices=list(tch_codecs.keys()), help="TCH-F speech codec [default=FR]")
    tch.add_option("-o", "--output-tch", dest="speech_output_file", default="/tmp/speech.au.gsm", help="TCH/F speech output file (auto timestamped)")
    tch.add_option("--sub-channel", dest="tch_h_channel", default="0", type='intx', help="TCH/H sub-channel [default=0]")
    tch.add_option("--multi-rate", dest="multi_rate", default="", type='string', help="MultiRate config (hex)")
    tch.add_option("--voice-boundary", dest="enable_voice_boundary_detection", action="store_true", default=False, help="Enable voice boundary detection")
    parser.add_option_group(tch)

    out = OptionGroup(parser, 'Output Options')
    out.add_option("--udp-host", dest="udp_host", default="127.0.0.1", help="UDP collector host [default=127.0.0.1]")
    out.add_option("--udp-port", dest="udp_port", type="intx", default=4729, help="UDP collector port [default=4729]")
    parser.add_option_group(out)
    return parser

def _validate(options, parser):
    n_src = sum([bool(options.cfile), bool(options.burst_file), bool(options.live)])
    if n_src != 1: parser.error("Choose exactly one input source: --cfile, --burst-file, or --live")
    if not 0 <= options.timeslot <= 7: parser.error("Invalid timeslot (must be 0-7)")
    if options.subslot is not None and not 0 <= options.subslot <= 7: parser.error("Invalid subslot (must be 0-7)")
    if not 0 <= options.a5 <= 3: parser.error("Invalid A5 version")
    if options.live and not HAS_OSMOSDR: parser.error("Live mode requires gr-osmosdr")
    if options.use_gui and not HAS_QT: parser.error("--gui requires PyQt5 and gr-qtgui")
    if options.use_gui and not options.live: parser.error("--gui is only valid with --live")
    if options.live and options.fc is None and options.arfcn is None: parser.error("--live requires --fc or --arfcn")
    if options.cfile and options.fc is None and options.arfcn is None:
        sys.stderr.write("Warning: no --fc/--arfcn - running without automatic frequency offset correction.\n")

def main(argv=None):
    tch_codecs = _build_tch_codecs()
    parser = _build_parser(tch_codecs)
    options, _ = parser.parse_args(argv)
    _validate(options, parser)

    if options.arfcn:
        if not gsm.arfcn.is_valid_arfcn(options.arfcn): parser.error("Invalid ARFCN")
        options.fc = gsm.arfcn.arfcn2downlink(options.arfcn)

    options.speech_codec = tch_codecs.get(options.speech_codec)
    App(options).run()