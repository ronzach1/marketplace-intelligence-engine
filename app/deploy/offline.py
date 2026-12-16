"""Run Linux verification with kernel-enforced denial of IPv4/IPv6 sockets."""

import ctypes
import errno
import os
import socket
import sys


class ArgCompare(ctypes.Structure):
    _fields_ = [("arg", ctypes.c_uint), ("operation", ctypes.c_int),
                ("value", ctypes.c_uint64), ("second_value", ctypes.c_uint64)]


def block_ip_sockets():
    seccomp = ctypes.CDLL("libseccomp.so.2")
    seccomp.seccomp_init.argtypes = [ctypes.c_uint32]
    seccomp.seccomp_init.restype = ctypes.c_void_p
    seccomp.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    seccomp.seccomp_rule_add_array.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int,
                                              ctypes.c_uint, ctypes.POINTER(ArgCompare)]
    seccomp.seccomp_load.argtypes = [ctypes.c_void_p]
    seccomp.seccomp_release.argtypes = [ctypes.c_void_p]
    allow, deny, match_equal = 0x7FFF0000, 0x00050000 | errno.EPERM, 4
    context = seccomp.seccomp_init(allow)
    if not context:
        raise RuntimeError("Cannot create the offline syscall filter")
    try:
        syscall = seccomp.seccomp_syscall_resolve_name(b"socket")
        for family in (socket.AF_INET, socket.AF_INET6, socket.AF_PACKET):
            rule = ArgCompare(0, match_equal, family, 0)
            if seccomp.seccomp_rule_add_array(context, deny, syscall, 1, ctypes.byref(rule)):
                raise RuntimeError("Cannot add an offline syscall rule")
        if seccomp.seccomp_load(context):
            raise RuntimeError("Cannot enable the offline syscall filter")
    finally:
        seccomp.seccomp_release(context)

    for family in (socket.AF_INET, socket.AF_INET6):
        try:
            with socket.socket(family):
                raise RuntimeError("The network filter failed")
        except PermissionError:
            pass


if __name__ == "__main__":
    block_ip_sockets()
    os.execvp(sys.argv[1], sys.argv[1:])
