"""GPU Hub remote collector - READ ONLY.

Sent over SSH on every poll (`ssh <node> python - < remote_collect.py`) and prints one JSON document:
GPUs, GPU processes (owner, command, start time, container), per-process GPU activity, CPU, RAM and disks.
Nothing is installed on the remote server and nothing is changed there.
"""
import ctypes
import json
import os
import re
import shutil
import subprocess
import sys
import time

import psutil


def smi(args):
    out = subprocess.run(["nvidia-smi", *args, "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=20)
    return [[x.strip() for x in l.split(",")] for l in out.stdout.strip().splitlines() if l.strip()]


def num(x, cast=float):
    try:
        return cast(float(x))
    except (TypeError, ValueError):
        return None


def ticks(pid):
    try:
        s = open(f"/proc/{pid}/stat").read()
        return s[s.rindex(")") + 2:].split()[19]
    except (OSError, IndexError):
        return None


_cache = {}


def container(pid):
    try:
        m = re.search(r"(?:docker[-/])([0-9a-f]{64})", open(f"/proc/{pid}/cgroup").read())
    except OSError:
        return None
    if not m:
        return None
    cid = m.group(1)
    if cid not in _cache:
        info = dict(id=cid[:12], full_id=cid, name=cid[:12], image="?", restart="", project="", session=None, user=None)
        r = subprocess.run(["docker", "inspect", "--format",
                            '{{.Name}}|{{.Config.Image}}|{{.HostConfig.RestartPolicy.Name}}|'
                            '{{index .Config.Labels "com.docker.compose.project"}}|'
                            '{{index .Config.Labels "gpuhub.session"}}|{{index .Config.Labels "gpuhub.user"}}', cid],
                           capture_output=True, text=True, timeout=10)
        if r.returncode == 0:
            name, image, restart, project, sess, user = (r.stdout.strip().split("|") + [""] * 6)[:6]
            info.update(name=name.lstrip("/"), image=image, restart=restart, project=project,
                        session=int(sess) if sess.isdigit() else None, user=user or None)
        _cache[cid] = info
    return _cache[cid]


def chip_name():
    try:
        return subprocess.run(["sysctl", "-n", "machdep.cpu.brand_string"], capture_output=True, text=True, timeout=5).stdout.strip()
    except Exception:
        return "Apple Silicon"


def mac_gpu_busy(samples=5, gap=0.15):
    """GPU busy %, averaged over a short window. macOS publishes it in the I/O registry (no admin rights needed)."""
    vals = []
    for i in range(samples):
        if i:
            time.sleep(gap)
        try:
            out = subprocess.run(["/usr/sbin/ioreg", "-r", "-d", "1", "-w", "0", "-c", "IOAccelerator"],
                                 capture_output=True, text=True, timeout=5).stdout
        except (OSError, subprocess.SubprocessError):
            break
        v = [int(x) for x in re.findall(r'"Device Utilization %"=(\d+)', out)]
        if v:
            vals.append(max(v))
    return round(sum(vals) / len(vals)) if vals else None


def mac_footprint(pid):
    """Bytes a process really holds, as Activity Monitor shows it. RSS leaves out most memory given to the GPU, so a
    model server looks far smaller than it is. None if the process belongs to someone else."""
    try:
        buf = (ctypes.c_uint64 * 64)()                # rusage_info_v0: 16-byte uuid, then uint64s; phys_footprint is the 8th
        if ctypes.CDLL("/usr/lib/libproc.dylib").proc_pid_rusage(int(pid), 0, ctypes.byref(buf)) == 0:
            return buf[2 + 7] or None
    except (OSError, AttributeError):
        pass
    return None


def mac_sample():
    """Apple Silicon has no nvidia-smi: CPU and GPU share one unified memory, so it is reported as the
    'GPU memory', and the biggest memory users (model servers, notebooks) as its processes."""
    vm = psutil.virtual_memory()
    gpus = [dict(index=0, uuid="apple-unified", name=f"{chip_name()}, unified memory", util=mac_gpu_busy(),
                 mem_used=(vm.total - vm.available) // 2**20, mem_total=vm.total // 2**20, temp=None, power=None, power_limit=None)]
    procs = []
    for p in psutil.process_iter(["pid", "username", "name", "cmdline", "create_time", "memory_info"]):
        try:
            mi = p.info["memory_info"]
            if not mi:
                continue
            mem = max(mac_footprint(p.info["pid"]) or 0, mi.rss)
            if mem < 1 * 2**30:          # 1 GB and up
                continue
            cmd = " ".join(p.info["cmdline"] or []) or p.info["name"]
            procs.append(dict(gpu=0, pid=p.info["pid"], name=p.info["name"], owner=p.info["username"] or "?", cmd=cmd[:500],
                              start_time=p.info["create_time"], ticks=None, mem=mem // 2**20, rss_mb=mi.rss // 2**20,
                              container=None, util=None))
        except (psutil.Error, TypeError):
            continue
    return gpus, procs


def main():
    psutil.cpu_percent(interval=None)
    if shutil.which("nvidia-smi") is None and sys.platform == "darwin":
        gpus, procs = mac_sample()
        return finish(gpus, procs)
    gpus = [dict(index=int(r[0]), uuid=r[1], name=r[2], util=num(r[3], int), mem_used=num(r[4], int), mem_total=num(r[5], int),
                 temp=num(r[6], int), power=num(r[7]), power_limit=num(r[8]))
            for r in smi(["--query-gpu=index,uuid,name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw,power.limit"])]
    idx = {g["uuid"]: g["index"] for g in gpus}
    procs = []
    for r in smi(["--query-compute-apps=gpu_uuid,pid,process_name,used_memory"]):
        pid = num(r[1], int)
        if pid is None:
            continue
        owner, cmd, st, rss = "?", r[2], 0.0, None
        try:
            p = psutil.Process(pid)
            with p.oneshot():
                owner, st = p.username(), p.create_time()
                cmd = " ".join(p.cmdline()) or r[2]
                rss = p.memory_info().rss // 2**20
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
        procs.append(dict(gpu=idx.get(r[0], 0), pid=pid, name=r[2], owner=owner, cmd=cmd[:500], start_time=st,
                          ticks=ticks(pid), mem=num(r[3], int) or 0, rss_mb=rss, container=container(pid)))
    util = {}
    if procs:
        out = subprocess.run(["nvidia-smi", "pmon", "-c", "1", "-s", "u"], capture_output=True, text=True, timeout=20)
        for line in out.stdout.splitlines():
            parts = line.split()
            if not line.startswith("#") and len(parts) >= 4 and parts[1].isdigit():
                util[int(parts[1])] = 0 if parts[3] == "-" else (num(parts[3], int) or 0)
    for p in procs:
        p["util"] = util.get(p["pid"])
    finish(gpus, procs)


def finish(gpus, procs):
    vm = psutil.virtual_memory()
    sysinfo = dict(cpu=psutil.cpu_percent(interval=0.5), cores=psutil.cpu_count(), load=os.getloadavg(),
                   ram_used=(vm.total - vm.available) // 2**20, ram_total=vm.total // 2**20)
    disks, seen = [], set()
    for path, label in (("/", "System disk"), (os.path.expanduser("~"), "Home disk")):
        try:
            stv, dev = os.statvfs(path), os.stat(path).st_dev
        except OSError:
            continue
        if dev in seen:
            continue
        seen.add(dev)
        mount = path
        while not os.path.ismount(mount):
            mount = os.path.dirname(mount)
        disks.append(dict(label=label, mount=mount, total=stv.f_blocks * stv.f_frsize, free=stv.f_bavail * stv.f_frsize, also=""))
    print(json.dumps(dict(ts=time.time(), hostname=os.uname().nodename, os_user=psutil.Process().username(),
                          gpus=gpus, procs=procs, sys=sysinfo, disks=disks)))


main()
