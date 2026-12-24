"""Root-side mount for ring_fs, so the recorder needs no privilege at all.

The recorder serves its FUSE file system from an inherited /dev/fuse file
descriptor (libfuse >= 3.3 takes "/dev/fd/N" as the mount point and skips
mounting).  This module, run as root from the unit, makes the mount and
hands the fd to systemd's file-descriptor store; systemd passes it to the
service's main process (LISTEN_FDS / LISTEN_FDNAMES=ringfs).  The service
keeps NoNewPrivileges=yes and an empty CAP_SYS_ADMIN: no setuid
fusermount3 is ever run.

Unit lines (systemd >= 254, for FDPOLL; Debian 13 has 257)::

    NotifyAccess=exec
    FileDescriptorStoreMax=1
    ExecStartPre=+/usr/bin/nsenter -t 1 -m -- <python> -m <package>.ring_fs_mount mount <dir> <user>
    ExecStopPost=+/usr/bin/nsenter -t 1 -m -- <python> -m <package>.ring_fs_mount umount <dir>
    Environment=<PREFIX>_RING_FS=1 <PREFIX>_RING_FS_DIR=<dir>

Even a '+' command runs in a private mount namespace in current systemd,
and a mount made there dies with the command: the mount has to be made in
PID 1's namespace.  nsenter switches before Python starts; switching from
here (setns) fails with EINVAL once anything has started a thread, and
importing the package can (numpy's OpenBLAS pool, in wspr-recorder).
"""

from __future__ import annotations

import argparse
import ctypes
import errno
import os
import pwd
import select
import socket
import sys

FDNAME = "ringfs"

_MS_RDONLY, _MS_NOSUID, _MS_NODEV = 1, 2, 4
_MNT_DETACH = 2
_CLONE_NEWNS = 0x00020000

_libc = ctypes.CDLL(None, use_errno=True)


def _fail(what: str) -> None:
    e = ctypes.get_errno()
    raise OSError(e, f"{what}: {os.strerror(e)}")


def _join_host_mount_namespace() -> None:
    if os.readlink("/proc/self/ns/mnt") == os.readlink("/proc/1/ns/mnt"):
        return                          # nsenter -t 1 -m did it
    fd = os.open("/proc/1/ns/mnt", os.O_RDONLY | os.O_CLOEXEC)
    try:
        if _libc.setns(fd, _CLONE_NEWNS) != 0:
            e = ctypes.get_errno()
            hint = (" (this process has threads: run it under "
                    "'nsenter -t 1 -m --')" if e == errno.EINVAL else "")
            raise OSError(e, f"setns(PID 1 mount namespace): "
                             f"{os.strerror(e)}{hint}")
    finally:
        os.close(fd)


def _detach(path: str) -> None:
    if _libc.umount2(os.fsencode(path), _MNT_DETACH) != 0:
        e = ctypes.get_errno()
        if e not in (errno.EINVAL, errno.ENOENT):     # not mounted / no dir
            _fail(f"umount {path}")


def _notify(message: str, fds=()) -> None:
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        raise RuntimeError("NOTIFY_SOCKET is not set: run this from the unit "
                           "(ExecStartPre=+, NotifyAccess=exec)")
    if addr.startswith("@"):
        addr = "\0" + addr[1:]
    anc = [(socket.SOL_SOCKET, socket.SCM_RIGHTS,
            b"".join(bytes(ctypes.c_int(f)) for f in fds))] if fds else []
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM | socket.SOCK_CLOEXEC) as s:
        s.sendmsg([message.encode()], anc, 0, addr)


def _barrier(timeout: float = 5.0) -> None:
    """Wait until systemd has processed what we sent (sd_notify_barrier)."""
    r, w = os.pipe()
    try:
        _notify("BARRIER=1", [w])
        os.close(w)
        w = -1
        if not select.select([r], [], [], timeout)[0]:
            raise TimeoutError("systemd did not answer the notify barrier")
    finally:
        os.close(r)
        if w >= 0:
            os.close(w)


def mount(path: str, user: str, fsname: str) -> int:
    pw = pwd.getpwnam(user)
    _join_host_mount_namespace()
    _detach(path)                       # a mount left by a crash, if any
    os.makedirs(path, mode=0o755, exist_ok=True)
    fd = os.open("/dev/fuse", os.O_RDWR | os.O_CLOEXEC)
    data = (f"fd={fd},rootmode=40000,user_id={pw.pw_uid},"
            f"group_id={pw.pw_gid},default_permissions")
    if _libc.mount(fsname.encode(), os.fsencode(path), f"fuse.{fsname}".encode(),
                   _MS_RDONLY | _MS_NOSUID | _MS_NODEV, data.encode()) != 0:
        _fail(f"mount {path}")
    # Replace any fd a previous run of this unit left in the store (it is
    # dead: that run's ExecStopPost unmounted it).  FDPOLL=0: systemd must
    # not drop the fd on poll events, which a FUSE fd reports.
    _notify(f"FDSTOREREMOVE=1\nFDNAME={FDNAME}")
    _notify(f"FDSTORE=1\nFDNAME={FDNAME}\nFDPOLL=0", [fd])
    _barrier()
    os.close(fd)
    print(f"ring_fs: mounted {path} for {user}; fd handed to systemd", flush=True)
    return 0


def umount(path: str) -> int:
    _join_host_mount_namespace()
    _detach(path)
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("mount")
    m.add_argument("path")
    m.add_argument("user")
    m.add_argument("--fsname", default="ringfs")
    u = sub.add_parser("umount")
    u.add_argument("path")
    a = p.parse_args(argv)
    if a.cmd == "mount":
        return mount(a.path, a.user, a.fsname)
    return umount(a.path)


if __name__ == "__main__":
    sys.exit(main())
