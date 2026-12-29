# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Stage only declared release members and verify the target glibc sysroot before installation."""
import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import shutil
import struct
import subprocess
import zipfile

TARGETS = {
    # Rust triple, release arch, ELF class, e_machine, program interpreter
    "aarch64": ("aarch64-unknown-linux-gnu", "aarch64", 2, 183, "/lib/ld-linux-aarch64.so.1"),
    "x86_64": ("x86_64-unknown-linux-gnu", "x86_64", 2, 62, "/lib64/ld-linux-x86-64.so.2"),
    "arm": ("armv7-unknown-linux-gnueabihf", "armv7hf", 1, 40, "/lib/ld-linux-armhf.so.3"),
}
LICENSE_FILES = ("LICENSE", "NOTICE", "THIRD_PARTY_NOTICES.txt")
MEMBERS = ("roskva-agent", "observer/__init__.py", "observer/__main__.py",
           "observer/core.py", "shared_io/roskva_wire.py")
OPTIONAL_OBSERVER_MODULE = "observer/secure_readers.py"
# The split image installs only the graph observer and local transport.
# Exclude the CLI, preview, synthetic export fixture and callback providers.
ADAPTER_MEMBERS = (
    "adapters/__init__.py", "adapters/observer/__init__.py", "adapters/observer/__main__.py",
    "adapters/observer/core.py", "adapters/observer/secure_readers.py",
    "adapters/shared/__init__.py", "adapters/shared/roskva_wire.py",
)


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def observer_members(declared):
    if any(name in declared for name in ADAPTER_MEMBERS):
        require(OPTIONAL_OBSERVER_MODULE in declared and all(name in declared for name in ADAPTER_MEMBERS),
                "incomplete observer adapter set")
        return MEMBERS + (OPTIONAL_OBSERVER_MODULE,) + ADAPTER_MEMBERS
    # Minimal Roskva fixtures can omit the adapters and signed-reader module.
    return MEMBERS + ((OPTIONAL_OBSERVER_MODULE,) if OPTIONAL_OBSERVER_MODULE in declared else ())


def sha(data):
    return hashlib.sha256(data).hexdigest()


def inspect_elf(tool, path, *flags):
    return subprocess.check_output([tool, "-W", *flags, str(path)], text=True, env={**os.environ,"LC_ALL":"C"})


def check_header(body, arch):
    triple, _, size, machine, _ = TARGETS[arch]
    require(body[:6] == b"\x7fELF" + bytes([size,1]) and struct.unpack_from("<H",body,18)[0] == machine,
            "wrong ELF machine, bit width or endianness for " + triple)
    if arch == "arm":
        flags = struct.unpack_from("<I", body,36)[0]
        require(flags >> 24 == 5 and flags & 0x400 and not flags & 0x200, "ARM EABI5 hard-float required")


def stage(args):
    require(sha(args.archive.read_bytes()) == args.sha256, "release ZIP checksum mismatch")
    triple, label, _, _, interpreter = TARGETS[args.arch]
    with zipfile.ZipFile(args.archive) as release:
        names = release.namelist()
        require(len(names) == len(set(names)), "ambiguous duplicate ZIP member")
        manifest = json.loads(release.read("manifest.json"))
        require(tuple(manifest.get(k) for k in ("system","arch","rust_target","ros_distro"))
                == ("linux",label,triple,"lyrical"), "manifest differs from selected Lyrical Linux target")
        declared = manifest["sha256"]
        require("roskva-agent" in declared and "roskva-agent" in names,
                "expected a Roskva archive, rebuild pre-rename packages before staging")
        require((OPTIONAL_OBSERVER_MODULE in names) == (OPTIONAL_OBSERVER_MODULE in declared),
                "optional observer module must match the release manifest")
        members = observer_members(declared)
        if args.require_licenses or set(LICENSE_FILES).intersection(names) or set(LICENSE_FILES).intersection(declared):
            require(all(name in names and name in declared for name in LICENSE_FILES),
                    "missing release license or notice")
            members += LICENSE_FILES
        require(all(name in names for name in members)
                and all((name in names) == (name in declared) for name in ADAPTER_MEMBERS),
                "observer files must match the release manifest")
        payload = {name:release.read(name) for name in members}
    identities = {name:sha(body) for name,body in payload.items()}
    require(all(manifest["sha256"].get(name) == digest for name,digest in identities.items()), "member checksum mismatch")
    check_header(payload["roskva-agent"], args.arch)
    args.out.mkdir(parents=True, exist_ok=True)
    for name,body in payload.items():
        path=args.out/name
        path.parent.mkdir(parents=True,exist_ok=True)
        path.write_bytes(body)
    agent=args.out/"roskva-agent"
    elf=inspect_elf(args.readelf, agent, "-l","-d","-V")
    require(f"Requesting program interpreter: {interpreter}]" in elf, "unexpected ELF program interpreter")
    needed=re.findall(r"\(NEEDED\).*Shared library: \[([^]]+)\]",elf)
    require("libc.so.6" in needed, "expected glibc dependency")
    versions={}
    current=None
    for line in elf.splitlines():
        library=re.search(r"\bFile: (\S+)\s+Cnt:",line)
        if library:
            current=library[1]
            versions[current]=[]
        version=re.search(r"\bName: (\S+)\s+Flags:",line)
        if version and current:
            versions[current].append(version[1])
    require("libc.so.6" in versions and versions["libc.so.6"],"missing versioned glibc requirements")
    result=dict(archive_sha256=args.sha256,arch=args.arch,rust_target=triple,interpreter=interpreter,
                needed=needed,version_needs=versions,installed_release_members=identities)
    (args.out/"release.json").write_text(json.dumps(result,indent=2)+"\n")


def resolve_target(root, target):
    # Interpret every absolute symlink relative to the target, never the build host.
    parts=list(PurePosixPath(target).parts)
    here=root
    links=0
    while parts:
        piece=parts.pop(0)
        if piece=="/":
            here=root
        elif piece=="..":
            here=here.parent if here!=root else root
        else:
            here=here/piece
            if here.is_symlink():
                links+=1
                require(links<=40,"cyclic target symlink")
                parts=list(PurePosixPath(os.readlink(here)).parts)+parts
                here=here.parent
    return here


def sysroot(args):
    spec=json.loads(args.receipt.read_bytes())
    root=args.root.resolve(strict=True)
    expected=PurePosixPath(spec["interpreter"])
    selected=PurePosixPath(args.loader or str(expected))
    require(selected.is_absolute() and selected.name==expected.name and ".." not in selected.parts,
            "override must identify the same target glibc loader by absolute path")
    loader=resolve_target(root,str(selected))
    require(loader.is_file(),"target sysroot missing requested loader "+spec["interpreter"])
    check_header(loader.read_bytes()[:64],spec["arch"])
    dirs={str(selected.parent),args.base_libdir,args.libdir}
    libs={}
    for name in set(spec["needed"]) | set(spec["version_needs"]):
        require(PurePosixPath(name).name==name,"invalid ELF library name")
        choices=[resolve_target(root,str(PurePosixPath(d)/name)) for d in sorted(dirs)]
        matches={p for p in choices if p.is_file()}
        require(len(matches)==1,"missing or ambiguous target library "+name)
        lib=matches.pop()
        check_header(lib.read_bytes()[:64],spec["arch"])
        definitions=inspect_elf(args.readelf,lib,"-V").split("Version needs section")[0]
        symbols=set(re.findall(r"\bName: (\S+)",definitions))
        absent=set(spec["version_needs"].get(name,[]))-symbols
        require(not absent,f"{name} does not define required versions {sorted(absent)}")
        libs[name]=str(lib.relative_to(root))
    print(json.dumps(dict(verified_target_loader=str(loader.relative_to(root)),verified_libraries=libs),sort_keys=True))


def install(args):
    args.receipt=args.stage/"release.json"
    sysroot(args)
    receipt=json.loads(args.receipt.read_bytes())
    identities = receipt["installed_release_members"]
    members = observer_members(identities)
    licenses = LICENSE_FILES if "LICENSE" in identities else ()
    require(set(identities) == set(members + licenses) and
            all(sha((args.stage/name).read_bytes())==identities[name] for name in members + licenses),
            "staged member changed after release verification")
    for directory in (args.bindir,args.libexecdir):
        path=PurePosixPath(directory)
        require(path.is_absolute() and ".." not in path.parts,"absolute target package directories required")
    bin_target=args.dest/args.bindir.lstrip("/")
    libexec=PurePosixPath(args.libexecdir)/"roskva"
    lib_target=args.dest/str(libexec).lstrip("/")
    bin_target.mkdir(parents=True,exist_ok=True)
    agent=bin_target/"roskva-agent"
    if args.loader:
        lib_target.mkdir(parents=True,exist_ok=True)
        argv=(args.loader,str(libexec/"roskva-agent"))
        agent.write_text('#!/bin/sh\nexec '+shlex.join(argv)+' "$@"\n')
        agent.chmod(0o755)
        agent=lib_target/"roskva-agent"
    shutil.copyfile(args.stage/"roskva-agent",agent)
    agent.chmod(0o755)
    if licenses:
        lib_target.mkdir(parents=True, exist_ok=True)
        for name in licenses:
            shutil.copyfile(args.stage/name, lib_target/name)
            (lib_target/name).chmod(0o644)
    if args.observer:
        for name in members[1:]:
            out=lib_target/name
            out.parent.mkdir(parents=True,exist_ok=True)
            shutil.copyfile(args.stage/name,out)
            out.chmod(0o644)
        wrapper=bin_target/"roskva-observer"
        wrapper.write_text(args.observer_wrapper.read_text().replace("@LIBEXECDIR@",args.libexecdir).replace("@BINDIR@",args.bindir))
        wrapper.chmod(0o755)


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    cmds=p.add_subparsers(dest="action",required=True)
    s=cmds.add_parser("stage")
    s.add_argument("--require-licenses", action="store_true", help="required for new BitBake packages")
    s.add_argument("--archive",type=Path,required=True)
    s.add_argument("--sha256",required=True)
    s.add_argument("--arch",required=True,choices=TARGETS)
    s.add_argument("--out",type=Path,required=True)
    r=cmds.add_parser("sysroot")
    r.add_argument("--receipt",type=Path,required=True)
    i=cmds.add_parser("install")
    i.add_argument("--stage",type=Path,required=True)
    i.add_argument("--dest",type=Path,required=True)
    i.add_argument("--bindir",required=True)
    i.add_argument("--libexecdir",required=True)
    i.add_argument("--observer",action="store_true")
    i.add_argument("--observer-wrapper",type=Path,required=True)
    for cmd in (r,i):
        cmd.add_argument("--loader",default="")
        cmd.add_argument("--root",type=Path,required=True)
        cmd.add_argument("--base-libdir",required=True)
        cmd.add_argument("--libdir",required=True)
    for command in [s,r,i]:
        command.add_argument("--readelf",default="readelf")
    args=p.parse_args()
    {"stage":stage,"sysroot":sysroot,"install":install}[args.action](args)
