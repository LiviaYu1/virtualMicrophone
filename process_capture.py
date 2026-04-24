"""
Windows WASAPI Per-Process Audio Loopback Capture
Requires Windows 10 Build 19041+ (20H1).

Captures audio exclusively from the target PID — no system-wide loopback, no echo.
Uses AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK via ActivateAudioInterfaceAsync.
Pure ctypes — no extra dependencies beyond the stdlib.
"""

import ctypes
import ctypes.wintypes as wt
from ctypes import POINTER, byref
import threading
import time

_ole32    = ctypes.windll.ole32
_kernel32 = ctypes.windll.kernel32

HRESULT = ctypes.c_long


def _hr(val: int, msg: str = "") -> int:
    if val < 0:
        raise OSError(f"{msg}: HRESULT=0x{val & 0xFFFFFFFF:08X}")
    return val


# ── GUID ──────────────────────────────────────────────────────────────────────

class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_ulong),
        ("Data2", ctypes.c_ushort),
        ("Data3", ctypes.c_ushort),
        ("Data4", ctypes.c_ubyte * 8),
    ]


def _guid(s: str) -> GUID:
    s = s.strip("{}")
    p = s.split("-")
    raw = bytes.fromhex(p[3] + p[4])
    return GUID(Data1=int(p[0], 16), Data2=int(p[1], 16), Data3=int(p[2], 16),
                Data4=(ctypes.c_ubyte * 8)(*raw))


_CLSID_MMDeviceEnumerator = _guid("{BCDE0395-E52F-467C-8E3D-C4579291692E}")
_IID_IMMDeviceEnumerator  = _guid("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
_IID_IAudioClient         = _guid("{1CB9AD4C-DBFA-4C32-B178-C2F568A703B2}")
_IID_IAudioCaptureClient  = _guid("{C8ADBD64-E71E-48A0-A4DE-185C395CD317}")

_KSDATAFORMAT_SUBTYPE_PCM        = _guid("{00000001-0000-0010-8000-00AA00389B71}")
_KSDATAFORMAT_SUBTYPE_IEEE_FLOAT = _guid("{00000003-0000-0010-8000-00AA00389B71}")


# ── Audio format structures ───────────────────────────────────────────────────

class WAVEFORMATEX(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("wFormatTag",      ctypes.c_ushort),
        ("nChannels",       ctypes.c_ushort),
        ("nSamplesPerSec",  ctypes.c_ulong),
        ("nAvgBytesPerSec", ctypes.c_ulong),
        ("nBlockAlign",     ctypes.c_ushort),
        ("wBitsPerSample",  ctypes.c_ushort),
        ("cbSize",          ctypes.c_ushort),
    ]


class WAVEFORMATEXTENSIBLE(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("Format",              WAVEFORMATEX),
        ("wValidBitsPerSample", ctypes.c_ushort),
        ("dwChannelMask",       ctypes.c_ulong),
        ("SubFormat",           GUID),
    ]


WAVE_FORMAT_PCM        = 1
WAVE_FORMAT_IEEE_FLOAT = 3
WAVE_FORMAT_EXTENSIBLE = 0xFFFE


# ── AUDIOCLIENT_ACTIVATION_PARAMS ─────────────────────────────────────────────

_AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK      = 1
_PROCESS_LOOPBACK_MODE_INCLUDE_TARGET_PROCESS_TREE = 0


class _ProcessLoopbackParams(ctypes.Structure):
    _fields_ = [("ProcessId", wt.DWORD), ("ProcessLoopbackMode", ctypes.c_uint32)]


class _AudioclientActivationParams(ctypes.Structure):
    _fields_ = [
        ("ActivationType",       ctypes.c_uint32),
        ("ProcessLoopbackParams", _ProcessLoopbackParams),
    ]


_VT_BLOB = 0x0041

# ── WASAPI stream flags / share mode ─────────────────────────────────────────

_AUDCLNT_SHAREMODE_SHARED             = 0
_AUDCLNT_STREAMFLAGS_LOOPBACK         = 0x00020000
_AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM   = 0x80000000
_AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY = 0x08000000
_AUDCLNT_BUFFERFLAGS_SILENT           = 0x2
_COINIT_MULTITHREADED                 = 0x0
_CLSCTX_INPROC_SERVER                 = 0x1

# IAudioClient vtable indices
_AC_INITIALIZE    = 3
_AC_GET_MIX_FMT   = 8
_AC_START         = 10
_AC_STOP          = 11
_AC_GET_SERVICE   = 14

# IAudioCaptureClient vtable indices
_CC_GET_BUFFER        = 3
_CC_RELEASE_BUFFER    = 4
_CC_GET_NEXT_PKT_SIZE = 5

_PTR_SZ = ctypes.sizeof(ctypes.c_void_p)


# ── COM vtable call helper ────────────────────────────────────────────────────

def _vcall(this: int, idx: int, proto, *args):
    """Call COM vtable method at index `idx` on object at address `this`."""
    vtable = ctypes.c_void_p.from_address(this).value
    fn_ptr = ctypes.c_void_p.from_address(vtable + idx * _PTR_SZ).value
    return proto(fn_ptr)(this, *args)


def _release(ptr: int):
    if ptr:
        _vcall(ptr, 2, ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p))


# ── IActivateAudioInterfaceCompletionHandler (Python COM object) ──────────────

_QI_PROTO  = ctypes.WINFUNCTYPE(HRESULT, ctypes.c_void_p, POINTER(GUID), POINTER(ctypes.c_void_p))
_AR_PROTO  = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)
_REL_PROTO = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)
_AC_PROTO  = ctypes.WINFUNCTYPE(HRESULT, ctypes.c_void_p, ctypes.c_void_p)


class _ActivationHandler:
    """
    Minimal Python COM object implementing
    IActivateAudioInterfaceCompletionHandler.
    Builds its own vtable via ctypes function pointers.
    """

    def __init__(self):
        self._done     = threading.Event()
        self._async_op = 0

        # Keep strong refs — Python GC must not collect these callbacks
        self._cb_qi  = _QI_PROTO(self._qi)
        self._cb_ar  = _AR_PROTO(lambda t: 1)
        self._cb_rel = _REL_PROTO(lambda t: 1)
        self._cb_ac  = _AC_PROTO(self._ac)

        Vt = ctypes.c_void_p * 4
        self._vtable = Vt(
            ctypes.cast(self._cb_qi,  ctypes.c_void_p).value or 0,
            ctypes.cast(self._cb_ar,  ctypes.c_void_p).value or 0,
            ctypes.cast(self._cb_rel, ctypes.c_void_p).value or 0,
            ctypes.cast(self._cb_ac,  ctypes.c_void_p).value or 0,
        )
        # A COM object's first word is a pointer to its vtable
        self._obj = (ctypes.c_void_p * 1)(ctypes.addressof(self._vtable))

    @property
    def ptr(self) -> int:
        """Raw COM pointer (IActivateAudioInterfaceCompletionHandler*)."""
        return ctypes.addressof(self._obj)

    def _qi(self, this, riid, ppv):
        ctypes.cast(ppv, POINTER(ctypes.c_void_p))[0] = self.ptr
        return 0  # S_OK

    def _ac(self, this, async_op):
        self._async_op = async_op
        self._done.set()
        return 0  # S_OK

    def wait(self, timeout: float = 12.0) -> bool:
        return self._done.wait(timeout)

    def get_audio_client(self) -> int:
        """
        Call IActivateAudioInterfaceAsyncOperation::GetActivateResult
        to retrieve the IAudioClient*.
        """
        _GET_RESULT = ctypes.WINFUNCTYPE(
            HRESULT, ctypes.c_void_p,
            POINTER(HRESULT), POINTER(ctypes.c_void_p),
        )
        act_hr = HRESULT()
        ac     = ctypes.c_void_p()
        _hr(_vcall(self._async_op, 3, _GET_RESULT, byref(act_hr), byref(ac)),
            "GetActivateResult")
        _hr(act_hr.value, "Process loopback activation result")
        return ac.value


# ── ProcessLoopbackCapture ────────────────────────────────────────────────────

class ProcessLoopbackCapture:
    """
    Captures audio output of a specific Windows process (by PID) using
    WASAPI ``AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK``.

    Requires Windows 10 Build 19041 (20H1) or later.
    Captures *only* the target process — no system-wide loopback, no echo.

    Usage::

        cap = ProcessLoopbackCapture(pid)
        cap.start()                        # blocks until ready, raises on error
        raw = cap.read(num_bytes)          # bytes or None if buffer not filled yet
        cap.stop()

    Public attributes set after ``start()``::

        cap.sample_rate      (int)   e.g. 48000
        cap.channels         (int)   e.g. 2
        cap.block_align      (int)   bytes per frame
        cap.bits_per_sample  (int)   e.g. 32
        cap.is_float         (bool)  True → IEEE float32; False → PCM int
    """

    def __init__(self, pid: int):
        self._pid        = pid
        self._buf        = bytearray()
        self._lock       = threading.Lock()
        self._running    = False
        self._thread: threading.Thread | None = None
        self._init_done  = threading.Event()
        self._error: Exception | None = None

        # Exposed format info (set in _init)
        self.sample_rate:     int  = 0
        self.channels:        int  = 0
        self.block_align:     int  = 0
        self.bits_per_sample: int  = 0
        self.is_float:        bool = True

        self._ac: int = 0   # IAudioClient*
        self._cc: int = 0   # IAudioCaptureClient*

        try:
            _mmdevapi = ctypes.WinDLL("mmdevapi.dll")
            self._ActivateAsync = _mmdevapi.ActivateAudioInterfaceAsync
            self._ActivateAsync.restype = HRESULT
            self._ActivateAsync.argtypes = [
                ctypes.c_wchar_p,    # deviceInterfacePath
                POINTER(GUID),       # riid
                ctypes.c_void_p,     # activationParams (PROPVARIANT*)
                ctypes.c_void_p,     # completionHandler
                ctypes.c_void_p,     # asyncOperation (out)
            ]
        except (OSError, AttributeError) as exc:
            raise OSError(
                "ActivateAudioInterfaceAsync 不可用 — 需要 Windows 10 Build 19041+") from exc

    # ── public interface ──────────────────────────────────────────────────────

    def start(self):
        """Initialize and start capture. Blocks until ready. Raises on error."""
        self._running = True
        self._thread  = threading.Thread(target=self._worker, daemon=True)
        self._thread.start()
        if not self._init_done.wait(timeout=15.0):
            self._running = False
            raise OSError("ProcessLoopbackCapture: 初始化超时")
        if self._error:
            raise self._error

    def stop(self):
        """Stop capture and release COM resources."""
        self._running = False
        if self._thread:
            self._thread.join(timeout=3.0)
        # _cleanup is called inside the thread; calling again is harmless
        self._cleanup()

    def read(self, num_bytes: int) -> bytes | None:
        """
        Return `num_bytes` from the internal buffer, or None if not enough
        data is available yet.
        """
        with self._lock:
            if len(self._buf) >= num_bytes:
                chunk = bytes(self._buf[:num_bytes])
                del self._buf[:num_bytes]
                return chunk
        return None

    @property
    def error(self) -> Exception | None:
        return self._error

    # ── internal ──────────────────────────────────────────────────────────────

    def _get_system_mix_format(self):
        """
        Obtain the mix format of the default render endpoint via the standard
        IMMDeviceEnumerator path.  The process-loopback IAudioClient does not
        implement GetMixFormat, so we query a temporary normal IAudioClient
        instead and copy the returned WAVEFORMATEX bytes.

        Side-effects: sets self.sample_rate / .channels / .block_align /
        .bits_per_sample / .is_float.

        Returns a ctypes byte array containing the WAVEFORMATEX (or
        WAVEFORMATEXTENSIBLE) structure, kept alive for the caller.
        """
        enum_ptr = ctypes.c_void_p()
        _hr(_ole32.CoCreateInstance(
            byref(_CLSID_MMDeviceEnumerator), None, _CLSCTX_INPROC_SERVER,
            byref(_IID_IMMDeviceEnumerator), byref(enum_ptr),
        ), "CoCreateInstance(IMMDeviceEnumerator)")

        _GDEF_P = ctypes.WINFUNCTYPE(
            HRESULT, ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
            POINTER(ctypes.c_void_p))
        dev_ptr = ctypes.c_void_p()
        _hr(_vcall(enum_ptr.value, 4, _GDEF_P, 0, 0, byref(dev_ptr)),
            "GetDefaultAudioEndpoint")
        _release(enum_ptr.value)

        # IMMDevice::Activate(IID_IAudioClient) — vtable index 3
        _ACT_P = ctypes.WINFUNCTYPE(
            HRESULT, ctypes.c_void_p, POINTER(GUID), ctypes.c_uint32,
            ctypes.c_void_p, POINTER(ctypes.c_void_p))
        tmp_ac = ctypes.c_void_p()
        _hr(_vcall(dev_ptr.value, 3, _ACT_P,
                   byref(_IID_IAudioClient), _CLSCTX_INPROC_SERVER,
                   None, byref(tmp_ac)),
            "IMMDevice::Activate(IAudioClient)")
        _release(dev_ptr.value)

        _GMIX_P = ctypes.WINFUNCTYPE(
            HRESULT, ctypes.c_void_p, POINTER(ctypes.c_void_p))
        fmt_ptr = ctypes.c_void_p()
        _hr(_vcall(tmp_ac.value, _AC_GET_MIX_FMT, _GMIX_P, byref(fmt_ptr)),
            "GetMixFormat")
        _release(tmp_ac.value)

        wfx = WAVEFORMATEX.from_address(fmt_ptr.value)
        self.sample_rate     = wfx.nSamplesPerSec
        self.channels        = wfx.nChannels
        self.block_align     = wfx.nBlockAlign
        self.bits_per_sample = wfx.wBitsPerSample

        fmt_tag = wfx.wFormatTag
        if fmt_tag == WAVE_FORMAT_EXTENSIBLE:
            ext = WAVEFORMATEXTENSIBLE.from_address(fmt_ptr.value)
            self.is_float = (
                ext.SubFormat.Data1 == _KSDATAFORMAT_SUBTYPE_IEEE_FLOAT.Data1)
        else:
            self.is_float = (fmt_tag == WAVE_FORMAT_IEEE_FLOAT)

        # Copy the format bytes before freeing the COM allocation
        total = ctypes.sizeof(WAVEFORMATEX) + wfx.cbSize
        raw   = (ctypes.c_byte * total)()
        ctypes.memmove(raw, fmt_ptr.value, total)
        _ole32.CoTaskMemFree(ctypes.c_void_p(fmt_ptr.value))
        return raw

    def _worker(self):
        """Background MTA-COM thread: initialize then run the capture loop."""
        _ole32.CoInitializeEx(None, _COINIT_MULTITHREADED)
        try:
            self._init()
            self._init_done.set()
            self._capture_loop()
        except Exception as exc:
            self._error = exc
            self._init_done.set()
        finally:
            self._cleanup()
            _ole32.CoUninitialize()

    def _init(self):
        """
        1. ActivateAudioInterfaceAsync with process-loopback params.
        2. Initialize IAudioClient + start IAudioCaptureClient.

        Per Microsoft docs, AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK
        requires the virtual path "VAD\\Process_Loopback" as the device
        interface path — NOT a real render endpoint ID.
        """
        device_id = "VAD\\Process_Loopback"

        # Build AUDIOCLIENT_ACTIVATION_PARAMS
        params = _AudioclientActivationParams()
        params.ActivationType = _AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK
        params.ProcessLoopbackParams.ProcessId = self._pid
        params.ProcessLoopbackParams.ProcessLoopbackMode = \
            _PROCESS_LOOPBACK_MODE_INCLUDE_TARGET_PROCESS_TREE

        # Build PROPVARIANT{VT_BLOB} manually (64-bit offsets):
        #   [0]  vt       USHORT  (2 bytes)
        #   [2]  reserved 6 bytes
        #   [8]  cbSize   ULONG   (4 bytes)
        #   [12] pad      4 bytes  (pointer alignment)
        #   [16] pBlobData BYTE*  (8 bytes)
        #   Total: 24 bytes
        pv = (ctypes.c_byte * 24)()
        ctypes.c_ushort.from_buffer(pv, 0).value  = _VT_BLOB
        ctypes.c_ulong.from_buffer(pv,  8).value  = ctypes.sizeof(params)
        ctypes.c_void_p.from_buffer(pv, 16).value = ctypes.addressof(params)

        handler  = _ActivationHandler()
        async_op = ctypes.c_void_p()

        _hr(self._ActivateAsync(
            device_id,
            byref(_IID_IAudioClient),
            pv,
            ctypes.c_void_p(handler.ptr),
            byref(async_op),
        ), "ActivateAudioInterfaceAsync")

        if not handler.wait(12.0):
            raise OSError(
                "进程音频激活超时 — 目标进程是否还在运行？")

        ac = handler.get_audio_client()
        if handler._async_op:
            _release(handler._async_op)

        # Get the actual audio engine mix format from the default render
        # device (process loopback IAudioClient does not implement GetMixFormat).
        fmt_raw = self._get_system_mix_format()

        # ── Initialize — AUDCLNT_STREAMFLAGS_LOOPBACK is required per docs ───
        _INIT = ctypes.WINFUNCTYPE(
            HRESULT, ctypes.c_void_p,
            ctypes.c_int,    # ShareMode
            ctypes.c_uint32, # StreamFlags
            ctypes.c_int64,  # hnsBufferDuration
            ctypes.c_int64,  # hnsPeriodicity
            ctypes.c_void_p, # *pFormat
            ctypes.c_void_p, # AudioSessionGuid
        )
        _hr(_vcall(ac, _AC_INITIALIZE, _INIT,
            _AUDCLNT_SHAREMODE_SHARED,
            _AUDCLNT_STREAMFLAGS_LOOPBACK,
            0, 0, ctypes.addressof(fmt_raw), None,
        ), "IAudioClient::Initialize")

        # ── GetService → IAudioCaptureClient ─────────────────────────────────
        _GSVC = ctypes.WINFUNCTYPE(
            HRESULT, ctypes.c_void_p, POINTER(GUID), POINTER(ctypes.c_void_p))
        cc = ctypes.c_void_p()
        _hr(_vcall(ac, _AC_GET_SERVICE, _GSVC,
                   byref(_IID_IAudioCaptureClient), byref(cc)),
            "GetService(IAudioCaptureClient)")

        # ── Start ─────────────────────────────────────────────────────────────
        _START = ctypes.WINFUNCTYPE(HRESULT, ctypes.c_void_p)
        _hr(_vcall(ac, _AC_START, _START), "IAudioClient::Start")

        self._ac = ac
        self._cc = cc.value

    def _capture_loop(self):
        """Poll IAudioCaptureClient and accumulate audio bytes."""
        cc          = self._cc
        block_align = self.block_align
        max_buf     = block_align * self.sample_rate * 2   # 2-second cap

        _GNPKT = ctypes.WINFUNCTYPE(HRESULT, ctypes.c_void_p, POINTER(ctypes.c_uint32))
        _GBUF  = ctypes.WINFUNCTYPE(
            HRESULT, ctypes.c_void_p,
            POINTER(ctypes.c_void_p),  # ppData
            POINTER(ctypes.c_uint32),  # pNumFrames
            POINTER(ctypes.c_uint32),  # pdwFlags
            POINTER(ctypes.c_uint64),  # pu64DevicePosition
            POINTER(ctypes.c_uint64),  # pu64QPCPosition
        )
        _RBUF  = ctypes.WINFUNCTYPE(HRESULT, ctypes.c_void_p, ctypes.c_uint32)

        while self._running:
            pkt = ctypes.c_uint32()
            hr  = _vcall(cc, _CC_GET_NEXT_PKT_SIZE, _GNPKT, byref(pkt))
            if hr < 0:
                self._error = OSError(
                    f"GetNextPacketSize HRESULT=0x{hr & 0xFFFFFFFF:08X}")
                break

            if pkt.value == 0:
                time.sleep(0.005)
                continue

            data_ptr = ctypes.c_void_p()
            n_frames = ctypes.c_uint32()
            flags    = ctypes.c_uint32()
            dev_pos  = ctypes.c_uint64()
            qpc_pos  = ctypes.c_uint64()

            hr = _vcall(cc, _CC_GET_BUFFER, _GBUF,
                        byref(data_ptr), byref(n_frames), byref(flags),
                        byref(dev_pos), byref(qpc_pos))
            if hr < 0:
                self._error = OSError(
                    f"GetBuffer HRESULT=0x{hr & 0xFFFFFFFF:08X}")
                break

            n = n_frames.value
            if n > 0:
                n_bytes = n * block_align
                if flags.value & _AUDCLNT_BUFFERFLAGS_SILENT:
                    chunk = bytes(n_bytes)
                else:
                    chunk = bytes(
                        (ctypes.c_char * n_bytes).from_address(data_ptr.value))
                with self._lock:
                    self._buf.extend(chunk)
                    if len(self._buf) > max_buf:
                        del self._buf[:len(self._buf) - max_buf]

            _vcall(cc, _CC_RELEASE_BUFFER, _RBUF, n)

    def _cleanup(self):
        if self._ac:
            try:
                _STOP = ctypes.WINFUNCTYPE(HRESULT, ctypes.c_void_p)
                _vcall(self._ac, _AC_STOP, _STOP)
            except Exception:
                pass
            _release(self._ac)
            self._ac = 0
        if self._cc:
            _release(self._cc)
            self._cc = 0
