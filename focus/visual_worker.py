"""Install a kernel network backstop before exec (adapted from KidAgent)."""
import sys
import ctypes as c
import errno
import os
import socket


def restrict_network():
    if not os.path.isdir('/proc/self/fd'):
        raise RuntimeError('Cannot check player network descriptors.')
    for fd in os.listdir('/proc/self/fd'):
        try:
            if os.readlink(f'/proc/self/fd/{fd}').startswith('socket:'):
                os.close(int(fd))
        except FileNotFoundError:
            pass
    sec = c.CDLL('libseccomp.so.2')
    sec.seccomp_init.argtypes = [c.c_uint32]
    sec.seccomp_init.restype = c.c_void_p
    sec.seccomp_syscall_resolve_name.argtypes = [c.c_char_p]
    sec.seccomp_rule_add_array.argtypes = [c.c_void_p, c.c_uint32, c.c_int, c.c_uint, c.c_void_p]
    sec.seccomp_load.argtypes = sec.seccomp_release.argtypes = [c.c_void_p]
    ctx = sec.seccomp_init(0x7fff0000)  # SCMP_ACT_ALLOW
    if not ctx:
        raise RuntimeError('Cannot initialize seccomp.')
    try:
        def deny(name):
            sysno = sec.seccomp_syscall_resolve_name(name)
            if sysno < 0 or sec.seccomp_rule_add_array(ctx, 0x00050000 | errno.EPERM, sysno, 0, None):
                raise RuntimeError('Cannot configure player network isolation.')

        deny(b'socket')
        deny(b'socketpair')
        for name in (b'io_uring_setup', b'io_uring_enter', b'io_uring_register'):
            deny(name)
        if sec.seccomp_load(ctx):
            raise RuntimeError('Cannot enforce player network isolation.')
    finally:
        sec.seccomp_release(ctx)
    for family in (socket.AF_INET, socket.AF_INET6):
        try:
            with socket.socket(family):
                raise RuntimeError('Player network isolation did not take effect.')
        except PermissionError:
            pass


if __name__ == '__main__':
    node, script = sys.argv[1:]
    restrict_network()
    os.execve(node, [node, '--max-old-space-size=96', script],
              {'PATH': os.defpath, 'LANG': 'C.UTF-8', 'UV_THREADPOOL_SIZE': '2'})
