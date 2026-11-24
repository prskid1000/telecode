"""Put llama.cpp's executables in an NVIDIA driver profile that keeps the GPU at full performance (Windows, NVAPI DRS).

Why: on this laptop the driver ran token generation in P4 with the memory at 9001 of 14001 MHz (generation is many short
kernels, which the driver reads as a light load). "Power management mode: Prefer maximum performance" keeps P0, and
"CUDA - Force P2 State: Off" stops the driver capping CUDA programs at P2 memory clocks. Same store as NVIDIA Control
Panel -> Manage 3D settings -> Program Settings; the profile shows up there as "Telecode LLM".

usage: python tools/nvidia_profile.py [--remove] [--show] [exe ...]   (default exes: llama-server.exe llama-bench.exe)
"""
from __future__ import annotations

import argparse
import ctypes
import sys

PROFILE = "Telecode LLM"
DEFAULT_EXES = ["llama-server.exe", "llama-bench.exe"]

PREFERRED_PSTATE_ID = 0x1057EB71   # Power management mode
PREFER_MAX = 1
CUDA_FORCE_P2_ID = 0x50166C5E      # CUDA - Force P2 State
CUDA_FORCE_P2_OFF = 0

NVAPI_OK = 0
NVAPI_PROFILE_NOT_FOUND = -163
NVAPI_EXECUTABLE_NOT_FOUND = -166
NVAPI_EXECUTABLE_ALREADY_IN_USE = -167

_IDS = {
    "Initialize": 0x0150E828, "DRS_CreateSession": 0x0694D52E, "DRS_DestroySession": 0xDAD9CFF8,
    "DRS_LoadSettings": 0x375DBD6B, "DRS_SaveSettings": 0xFCBC7E14, "DRS_FindProfileByName": 0x7E4A9A0B,
    "DRS_CreateProfile": 0xCC176068, "DRS_DeleteProfile": 0x17093206, "DRS_CreateApplication": 0x4347A9DE,
    "DRS_FindApplicationByName": 0xEEE566B2, "DRS_SetSetting": 0x577DD202, "DRS_GetSetting": 0x73BF8338,
    "GetErrorMessage": 0x6C2D048C, "DRS_GetBaseProfile": 0xDA8466A0,
}

U16 = ctypes.c_uint16
NVSTR = U16 * 2048


def _ver(struct, v):
    return ctypes.sizeof(struct) | (v << 16)


class PROFILE_V1(ctypes.Structure):
    _fields_ = [("version", ctypes.c_uint32), ("profileName", NVSTR), ("gpuSupport", ctypes.c_uint32),
                ("isPredefined", ctypes.c_uint32), ("numOfApps", ctypes.c_uint32), ("numOfSettings", ctypes.c_uint32)]


class APPLICATION_V1(ctypes.Structure):
    _fields_ = [("version", ctypes.c_uint32), ("isPredefined", ctypes.c_uint32), ("appName", NVSTR),
                ("userFriendlyName", NVSTR), ("launcher", NVSTR)]


class _VALUE(ctypes.Union):
    _fields_ = [("u32", ctypes.c_uint32), ("binary", ctypes.c_uint8 * 4100), ("wsz", NVSTR)]


class SETTING_V1(ctypes.Structure):
    _fields_ = [("version", ctypes.c_uint32), ("settingName", NVSTR), ("settingId", ctypes.c_uint32),
                ("settingType", ctypes.c_uint32), ("settingLocation", ctypes.c_uint32),
                ("isCurrentPredefined", ctypes.c_uint32), ("isPredefinedValid", ctypes.c_uint32),
                ("predefined", _VALUE), ("current", _VALUE)]


assert ctypes.sizeof(SETTING_V1) == 0x3020, ctypes.sizeof(SETTING_V1)


def _wstr(s: str) -> NVSTR:
    a = NVSTR()
    for i, c in enumerate(s[:2047]):
        a[i] = ord(c)
    return a


class NvApi:
    def __init__(self):
        self.dll = ctypes.WinDLL("nvapi64.dll")
        q = self.dll.nvapi_QueryInterface
        q.restype = ctypes.c_void_p
        q.argtypes = [ctypes.c_uint32]
        self._q = q
        self.call("Initialize")

    def fn(self, name, *argtypes):
        p = self._q(_IDS[name])
        if not p:
            raise RuntimeError(f"NVAPI has no {name}")
        return ctypes.CFUNCTYPE(ctypes.c_int, *argtypes)(p)

    def err(self, code: int) -> str:
        buf = ctypes.create_string_buffer(64)
        try:
            self.fn("GetErrorMessage", ctypes.c_int, ctypes.c_char_p)(code, buf)
            return buf.value.decode(errors="replace")
        except Exception:  # noqa: BLE001
            return str(code)

    def call(self, name, *args, argtypes=(), ok=(NVAPI_OK,)):
        r = self.fn(name, *argtypes)(*args)
        if r not in ok:
            raise RuntimeError(f"{name}: {self.err(r)} ({r})")
        return r


def main() -> int:
    if sys.platform != "win32":
        print("Windows only")
        return 1
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("exes", nargs="*", default=DEFAULT_EXES)
    ap.add_argument("--remove", action="store_true", help="delete the Telecode LLM profile")
    ap.add_argument("--show", action="store_true", help="print the profile's settings and exit")
    ap.add_argument("--global-p2-off", action="store_true",
                    help="set only 'CUDA - Force P2 State: Off' in the driver's base profile: every CUDA program (PyTorch too) may use P0")
    ap.add_argument("--global-p2-default", action="store_true", help="undo --global-p2-off (driver default: P2 forced)")
    a = ap.parse_args()

    nv = NvApi()
    VP = ctypes.c_void_p
    sess = VP()
    nv.call("DRS_CreateSession", ctypes.byref(sess), argtypes=(ctypes.POINTER(VP),))
    try:
        nv.call("DRS_LoadSettings", sess, argtypes=(VP,))
        if a.global_p2_off or a.global_p2_default:
            base = VP()
            nv.call("DRS_GetBaseProfile", sess, ctypes.byref(base), argtypes=(VP, ctypes.POINTER(VP)))
            st = SETTING_V1(version=_ver(SETTING_V1, 1), settingId=CUDA_FORCE_P2_ID, settingType=0)
            st.current.u32 = CUDA_FORCE_P2_OFF if a.global_p2_off else 1
            nv.call("DRS_SetSetting", sess, base, ctypes.byref(st), argtypes=(VP, VP, ctypes.POINTER(SETTING_V1)))
            nv.call("DRS_SaveSettings", sess, argtypes=(VP,))
            print("base profile: CUDA - Force P2 State =", "Off" if a.global_p2_off else "On (default)")
            return 0
        prof = VP()
        r = nv.call("DRS_FindProfileByName", sess, _wstr(PROFILE), ctypes.byref(prof),
                    argtypes=(VP, NVSTR, ctypes.POINTER(VP)), ok=(NVAPI_OK, NVAPI_PROFILE_NOT_FOUND))
        if a.remove:
            if r == NVAPI_OK:
                nv.call("DRS_DeleteProfile", sess, prof, argtypes=(VP, VP))
                nv.call("DRS_SaveSettings", sess, argtypes=(VP,))
                print(f"removed profile {PROFILE!r}")
            else:
                print("no profile to remove")
            return 0
        if a.show:
            if r != NVAPI_OK:
                print("profile not found")
                return 1
            for sid, label in ((PREFERRED_PSTATE_ID, "Power management mode"), (CUDA_FORCE_P2_ID, "CUDA - Force P2 State")):
                s = SETTING_V1(version=_ver(SETTING_V1, 1))
                rr = nv.call("DRS_GetSetting", sess, prof, sid, ctypes.byref(s), argtypes=(VP, VP, ctypes.c_uint32, ctypes.POINTER(SETTING_V1)),
                             ok=(NVAPI_OK, -160))
                print(f"{label}: {s.current.u32 if rr == NVAPI_OK else 'not set'}")
            return 0
        if r == NVAPI_PROFILE_NOT_FOUND:
            p = PROFILE_V1(version=_ver(PROFILE_V1, 1), profileName=_wstr(PROFILE))
            nv.call("DRS_CreateProfile", sess, ctypes.byref(p), ctypes.byref(prof), argtypes=(VP, ctypes.POINTER(PROFILE_V1), ctypes.POINTER(VP)))
            print(f"created profile {PROFILE!r}")
        targets = [prof]
        for exe in a.exes:
            app = APPLICATION_V1(version=_ver(APPLICATION_V1, 1), appName=_wstr(exe.lower()), userFriendlyName=_wstr(exe))
            rr = nv.call("DRS_CreateApplication", sess, prof, ctypes.byref(app), argtypes=(VP, VP, ctypes.POINTER(APPLICATION_V1)),
                         ok=(NVAPI_OK, NVAPI_EXECUTABLE_ALREADY_IN_USE))
            if rr == NVAPI_EXECUTABLE_ALREADY_IN_USE:
                other = VP()
                found = APPLICATION_V1(version=_ver(APPLICATION_V1, 1))
                nv.call("DRS_FindApplicationByName", sess, _wstr(exe.lower()), ctypes.byref(other), ctypes.byref(found),
                        argtypes=(VP, NVSTR, ctypes.POINTER(VP), ctypes.POINTER(APPLICATION_V1)))
                if other.value != prof.value:
                    print(f"{exe}: already in another profile, setting it there")
                    targets.append(other)
                else:
                    print(f"{exe}: already in {PROFILE!r}")
            else:
                print(f"{exe}: added")
        for t in targets:
            for sid, val in ((PREFERRED_PSTATE_ID, PREFER_MAX), (CUDA_FORCE_P2_ID, CUDA_FORCE_P2_OFF)):
                s = SETTING_V1(version=_ver(SETTING_V1, 1), settingId=sid, settingType=0)
                s.current.u32 = val
                nv.call("DRS_SetSetting", sess, t, ctypes.byref(s), argtypes=(VP, VP, ctypes.POINTER(SETTING_V1)))
        nv.call("DRS_SaveSettings", sess, argtypes=(VP,))
        print("saved: Power management mode = Prefer maximum performance, CUDA - Force P2 State = Off")
        return 0
    finally:
        nv.fn("DRS_DestroySession", VP)(sess)


if __name__ == "__main__":
    sys.exit(main())
