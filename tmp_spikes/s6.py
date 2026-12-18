import ctypes, ctypes.wintypes as wt, psutil, os
class BLOB(ctypes.Structure): _fields_=[("cbData", wt.DWORD),("pbData", ctypes.POINTER(ctypes.c_char))]
crypt=ctypes.windll.crypt32; k32=ctypes.windll.kernel32
def protect(data: bytes):
    b=BLOB(len(data), ctypes.cast(ctypes.create_string_buffer(data,len(data)), ctypes.POINTER(ctypes.c_char))); out=BLOB()
    assert crypt.CryptProtectData(ctypes.byref(b),None,None,None,None,0x1,ctypes.byref(out))
    r=ctypes.string_at(out.pbData,out.cbData); k32.LocalFree(out.pbData); return r
def unprotect(data: bytes):
    b=BLOB(len(data), ctypes.cast(ctypes.create_string_buffer(data,len(data)), ctypes.POINTER(ctypes.c_char))); out=BLOB()
    assert crypt.CryptUnprotectData(ctypes.byref(b),None,None,None,None,0x1,ctypes.byref(out))
    r=ctypes.string_at(out.pbData,out.cbData); k32.LocalFree(out.pbData); return r
k=os.urandom(32); print("dpapi roundtrip", unprotect(protect(k))==k)
class LII(ctypes.Structure): _fields_=[("cbSize",wt.UINT),("dwTime",wt.DWORD)]
l=LII(ctypes.sizeof(LII),0); print("lastinput", ctypes.windll.user32.GetLastInputInfo(ctypes.byref(l)), (k32.GetTickCount()-l.dwTime)/1000, "s idle")
p=psutil.Process(); p.nice(psutil.BELOW_NORMAL_PRIORITY_CLASS); print("nice", p.nice()); p.nice(psutil.NORMAL_PRIORITY_CLASS)
print("cores physical/logical", psutil.cpu_count(logical=False), psutil.cpu_count())
