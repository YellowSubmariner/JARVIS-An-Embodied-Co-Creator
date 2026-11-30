"""Read the team's existing generic Kortex credential through Windows CredReadW."""
import ctypes
from ctypes import wintypes
import hashlib
import os


class Credential(ctypes.Structure):
    _fields_ = [
        ("Flags", wintypes.DWORD), ("Type", wintypes.DWORD), ("TargetName", wintypes.LPWSTR),
        ("Comment", wintypes.LPWSTR), ("LastWritten", wintypes.FILETIME),
        ("BlobSize", wintypes.DWORD), ("Blob", ctypes.c_void_p), ("Persist", wintypes.DWORD),
        ("AttributeCount", wintypes.DWORD), ("Attributes", ctypes.c_void_p),
        ("TargetAlias", wintypes.LPWSTR), ("UserName", wintypes.LPWSTR),
    ]


def load(ip, username):
    if os.name != "nt":
        return None
    identity = (ip.strip().lower() + "\0" + username.strip()).encode("utf-8")
    target = "JARVIS-Robot-Console/Kortex/" + hashlib.sha256(identity).hexdigest()
    api = ctypes.WinDLL("Advapi32.dll", use_last_error=True)
    item = ctypes.POINTER(Credential)()
    api.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(type(item))]
    api.CredReadW.restype = wintypes.BOOL
    api.CredFree.argtypes = [ctypes.c_void_p]
    api.CredFree.restype = None
    if not api.CredReadW(target, 1, 0, ctypes.byref(item)):
        return None
    try:
        return ctypes.string_at(item.contents.Blob, item.contents.BlobSize).decode("utf-8")
    finally:
        api.CredFree(item)
