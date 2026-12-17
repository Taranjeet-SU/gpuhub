#!/usr/bin/env python3
"""GPU Hub workspace file helper (standard library only; runs on every GPU server).

    fs_helper.py <workspaces_root> <user|*> <op> [args...]

Ops: list <rel> [hidden]   usage   du   cat <rel>   zip <rel>   put <rel_dir> <name>   mkdir <rel>
     rename <rel> <new_name>   delete <rel>   delete_workspace
Every path is resolved and must stay inside <workspaces_root>/<user>; symlinks pointing outside are refused.
JSON results go to stdout; file data for cat/zip goes to stdout as raw bytes; put reads the file from stdin.
"""
import json
import os
import re
import shutil
import stat
import sys
import zipfile

MAX_SCAN = 20000                      # cap on files walked when sizing one folder in a listing
USER_RE = re.compile(r"^[a-z0-9._-]{3,40}$")
HIDDEN = {".venvs", ".cache", ".local", ".jupyter", ".ipython", ".ipynb_checkpoints", ".nv", ".config", ".npm", ".triton"}


def fail(msg, code=2):
    sys.stderr.write(msg + "\n")
    sys.exit(code)


def resolve(base, rel):
    rel = (rel or "").strip().lstrip("/")
    p = os.path.realpath(os.path.join(base, rel))
    if p != base and not p.startswith(base + os.sep):
        fail("That path is outside the workspace.")
    return p


def folder_size(path):
    total, n = 0, 0
    for root, dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass
            n += 1
            if n > MAX_SCAN:
                return total, False
    return total, True


def main():
    if len(sys.argv) < 4:
        fail(__doc__)
    root, user, op, args = os.path.realpath(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4:]
    if op == "du":                                   # every user's workspace size (admin overview)
        out = {}
        if os.path.isdir(root):
            for u in sorted(os.listdir(root)):
                d = os.path.join(root, u)
                if USER_RE.match(u) and os.path.isdir(d) and not os.path.islink(d):
                    size, exact = folder_size(d)
                    out[u] = dict(bytes=size, exact=exact, mtime=os.path.getmtime(d))
        print(json.dumps(out))
        return
    if not USER_RE.match(user):
        fail("Invalid user name.")
    base = os.path.join(root, user)
    if op == "usage":
        size, exact = folder_size(base) if os.path.isdir(base) else (0, True)
        print(json.dumps(dict(bytes=size, exact=exact, exists=os.path.isdir(base))))
        return
    if op == "delete_workspace":
        if os.path.isdir(base):
            shutil.rmtree(base)
        print(json.dumps(dict(ok=True)))
        return
    if not os.path.isdir(base):
        if op == "list":
            print(json.dumps(dict(path="", entries=[], exists=False)))
            return
        if op in ("put", "mkdir"):
            os.makedirs(base, exist_ok=True)
        else:
            fail("This workspace doesn't exist yet. It's created by the first session on this server.")
    base = os.path.realpath(base)

    if op == "list":
        p = resolve(base, args[0] if args else "")
        show_hidden = len(args) > 1 and args[1] == "1"
        if not os.path.isdir(p):
            fail("That folder doesn't exist.")
        entries = []
        with os.scandir(p) as it:
            for e in it:
                if not show_hidden and (e.name in HIDDEN or (e.name.startswith(".") and p == base)):
                    continue
                try:
                    st = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                is_dir = stat.S_ISDIR(st.st_mode)
                size, exact = folder_size(e.path) if is_dir else (st.st_size, True)
                entries.append(dict(name=e.name, dir=is_dir, link=stat.S_ISLNK(st.st_mode), size=size,
                                    exact=exact, mtime=st.st_mtime))
        entries.sort(key=lambda x: (not x["dir"], x["name"].lower()))
        print(json.dumps(dict(path=os.path.relpath(p, base) if p != base else "", entries=entries, exists=True)))
    elif op == "cat":
        p = resolve(base, args[0])
        if not os.path.isfile(p):
            fail("That file doesn't exist.")
        with open(p, "rb") as f:
            shutil.copyfileobj(f, sys.stdout.buffer, 1024 * 1024)
    elif op == "zip":                                # streamed zip of a folder (works on a pipe)
        p = resolve(base, args[0] if args else "")
        if not os.path.isdir(p):
            fail("That folder doesn't exist.")
        with zipfile.ZipFile(sys.stdout.buffer, "w", zipfile.ZIP_DEFLATED, allowZip64=True) as z:
            for r, dirs, files in os.walk(p):
                dirs[:] = [d for d in dirs if d not in HIDDEN]
                for f in files:
                    full = os.path.join(r, f)
                    if os.path.islink(full):
                        continue
                    z.write(full, os.path.relpath(full, p))
    elif op == "put":
        d = resolve(base, args[0])
        name = os.path.basename(args[1])
        if not name or name in (".", ".."):
            fail("Invalid file name.")
        os.makedirs(d, exist_ok=True)
        target = resolve(base, os.path.join(os.path.relpath(d, base), name))
        tmp = target + ".gpuhub-upload"
        with open(tmp, "wb") as f:
            shutil.copyfileobj(sys.stdin.buffer, f, 1024 * 1024)
        os.replace(tmp, target)
        print(json.dumps(dict(ok=True, size=os.path.getsize(target))))
    elif op == "mkdir":
        p = resolve(base, args[0])
        os.makedirs(p, exist_ok=True)
        print(json.dumps(dict(ok=True)))
    elif op == "rename":
        p = resolve(base, args[0])
        new = os.path.basename(args[1])
        if p == base or not new or new in (".", ".."):
            fail("Invalid name.")
        dest = resolve(base, os.path.join(os.path.dirname(os.path.relpath(p, base)), new))
        if os.path.exists(dest):
            fail("Something with that name already exists.")
        os.rename(p, dest)
        print(json.dumps(dict(ok=True)))
    elif op == "delete":
        p = resolve(base, args[0])
        if p == base:
            fail("Use delete_workspace to remove a whole workspace.")
        if os.path.isdir(p) and not os.path.islink(p):
            shutil.rmtree(p)
        elif os.path.lexists(p):
            os.remove(p)
        print(json.dumps(dict(ok=True)))
    else:
        fail("Unknown operation.")


main()
