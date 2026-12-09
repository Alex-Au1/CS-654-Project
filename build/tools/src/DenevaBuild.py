import gzip
import os
import re
import shutil
import tarfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional

from .Config import BuildConfig
from .Settings import Paths
from .Shell import ShellTools

NANOMSG_URL = "https://github.com/nanomsg/nanomsg/archive/refs/tags/0.5-beta.tar.gz"
JEMALLOC_URL = "https://github.com/jemalloc/jemalloc/releases/download/4.0.3/jemalloc-4.0.3.tar.bz2"
UBUNTU_ARCHIVE = "http://archive.ubuntu.com/ubuntu"
XENIAL_POCKETS = ["xenial-updates", "xenial"]    # first match wins
XENIAL_PKGS = ["libboost1.58-dev",              # header-only boost lockfree queue
               "iproute2", "libmnl0", "libelf1", "libxtables11", "libdb5.3", "libatm1",  # tc, for the node image
               "libselinux1", "libpcre3"]
IMAGE_DEBS = ["iproute2", "libmnl0", "libelf1", "libxtables11", "libdb5.3", "libatm1"]

NANOMSG_DEFINES = ["-DNN_HAVE_GCC", "-DNN_HAVE_LINUX", "-DNN_HAVE_STDINT", "-DNN_HAVE_EVENTFD", "-DNN_HAVE_PIPE",
                   "-DNN_HAVE_PIPE2", "-DNN_HAVE_CLOCK_MONOTONIC", "-DNN_HAVE_POLL", "-DNN_USE_EPOLL",
                   "-DNN_USE_IFADDRS", "-DNN_HAVE_ACCEPT4", "-DNN_HAVE_GETADDRINFO_A", "-DNN_HAVE_SOCKETPAIR",
                   "-DNN_HAVE_SEMAPHORE", "-DNN_HAVE_GCC_ATOMIC_BUILTINS", "-DNN_USE_EVENTFD", "-D_GNU_SOURCE"]
NANOMSG_HEADERS = ["nn.h", "inproc.h", "ipc.h", "tcp.h", "pair.h", "pubsub.h", "reqrep.h", "pipeline.h",
                   "survey.h", "bus.h"]


# SourcePatch: an exact-text fix applied to the private source copy. Fails loudly if it no longer applies.
@dataclass
class SourcePatch:
    name: str
    file: str
    old: str
    new: str
    why: str


SOURCE_PATCHES: List[SourcePatch] = [
    SourcePatch(
        name="client-affinity",
        file="client/client_main.cpp",
        old="pthread_attr_setaffinity_np(&attr, sizeof(cpu_set_t), &cpus);",
        new="/* repro: client affinity disabled */",
        why="Client threads are pinned to hard-coded CPU ids even with SET_AFFINITY=false. Inside a --cpuset-cpus "
            "container those CPUs are not allowed, so pthread_create fails silently and clients hang at 'Setup'."),
    SourcePatch(
        name="calvin-signed-epoch-timer",
        file="system/calvin_thread.cpp",
        old="bool ready = get_wall_clock() - simulation->last_seq_epoch_time >= g_seq_batch_time_limit;",
        new="bool ready = (int64_t)(get_wall_clock() - simulation->last_seq_epoch_time) >= "
            "(int64_t)g_seq_batch_time_limit; /* repro: signed */",
        why="Unsigned wall-clock difference wraps when CLOCK_REALTIME steps backwards (the WSL2 VM does this every "
            "30 s), making the CALVIN sequencer send batches nonstop (runaway). Signed: a step-back delays one epoch."),
    SourcePatch(
        name="pps-calvin-last-time",
        file="system/sequencer.cpp",
        old="en->list[id].seq_startts = last_time;",
        new="en->list[id].seq_startts = get_sys_clock(); /* repro: undeclared last_time */",
        why="Upstream bug: under CC_ALG == CALVIN && WORKLOAD == PPS this line uses an undeclared 'last_time', so "
            "PPS + CALVIN does not compile. seq_startts only feeds sequencer timing stats, so the current clock is a "
            "safe stand-in. Other builds are unaffected (the line is compiled out)."),
    SourcePatch(
        name="client-query-wrap-race",
        file="client/client_query.cpp",
        old="  uint64_t query_id = __sync_fetch_and_add(query_cnt[server_id], 1);\n"
            "  if(query_id > g_max_txn_per_part) {\n"
            "    __sync_bool_compare_and_swap(query_cnt[server_id],query_id+1,0);\n"
            "    query_id = __sync_fetch_and_add(query_cnt[server_id], 1);\n"
            "  }",
        new="  uint64_t query_id = __sync_fetch_and_add(query_cnt[server_id], 1) % (g_max_txn_per_part + 1);"
            " /* repro: race-free wrap */",
        why="Upstream race: when several client threads pass the end of the per-server query pool together, the "
            "compare-and-swap reset fails for all but one and the next fetch_add indexes past the vector "
            "(g_max_txn_per_part+4 entries), so runcl dies with Assertion `m_query' (seen on AWS at n=1/2, "
            "~30-60k txn/s per server: the 500k pool wraps every ~10 s). Modulo indexing cannot overrun."),
    SourcePatch(
        name="client-query-counter-init",
        file="client/client_query.cpp",
        old="    query_cnt[id] = (uint64_t*)mem_allocator.align_alloc(sizeof(uint64_t));",
        new="    query_cnt[id] = (uint64_t*)mem_allocator.align_alloc(sizeof(uint64_t));"
            " *query_cnt[id] = 0; /* repro: was uninitialized */",
        why="The per-server query counters were never initialized; start them at 0."),
]


# DepsFetcher: downloads third-party dependencies
class DepsFetcher:
    def __init__(self, paths: Paths):
        self.paths = paths

    def fetch(self):
        deps = self.paths.deps
        deps.mkdir(parents=True, exist_ok=True)
        ShellTools.download(NANOMSG_URL, deps / "nanomsg-0.5-beta.tar.gz")
        ShellTools.download(JEMALLOC_URL, deps / "jemalloc-4.0.3.tar.bz2")
        index = self._xenialIndex()
        for pkg in XENIAL_PKGS:
            if pkg not in index:
                raise RuntimeError(f"package {pkg} not found in xenial index")
            ShellTools.download(f"{UBUNTU_ARCHIVE}/{index[pkg]}", deps / "debs" / Path(index[pkg]).name)
        boostx = deps / "boostx"
        if not (boostx / "usr/include/boost/lockfree").is_dir():
            shutil.rmtree(boostx, ignore_errors=True)
            deb = next((deps / "debs").glob("libboost1.58-dev_*.deb"))
            ShellTools.run(["dpkg", "-x", str(deb), str(boostx)])
        ShellTools.log("deps ready in " + str(deps))

    def _xenialIndex(self) -> Dict[str, str]:
        index: Dict[str, str] = {}
        for pocket in XENIAL_POCKETS:
            gz = self.paths.deps / f"Packages-{pocket}.gz"
            ShellTools.download(f"{UBUNTU_ARCHIVE}/dists/{pocket}/main/binary-amd64/Packages.gz", gz)
            pkg = None
            with gzip.open(gz, "rt", errors="replace") as f:
                for line in f:
                    if line.startswith("Package: "):
                        pkg = line.split(None, 1)[1].strip()
                    elif line.startswith("Filename: ") and pkg and pkg not in index:
                        index[pkg] = line.split(None, 1)[1].strip()
        return index


# DenevaBuilder: Builder for constructing the Deneva build
class DenevaBuilder:
    def __init__(self, paths: Paths, config: BuildConfig, jobs: int = 12):
        self.paths = paths
        self.config = config
        self.jobs = jobs

    def buildDeps(self):
        self._buildNanomsg()
        self._buildJemalloc()
        shim = self.paths.prefix / "shim" / "sys"
        shim.mkdir(parents=True, exist_ok=True)
        (shim / "vtimes.h").write_text("")  # glibc >= 2.33 removed it; Deneva includes it but uses nothing from it

    def build(self, algs: List[str]):
        self.buildDeps()
        for alg in algs:
            self.buildAlg(alg)

    # buildAlg: outDir defaults to <work>/bin/<ALG>; srcDir (the private source copy) to <work>/src-<ALG>.
    # Variants of one protocol (e.g. one per NODE_CNT on AWS) pass their own outDir.
    def buildAlg(self, alg: str, outDir: Optional[Path] = None, srcDir: Optional[Path] = None) -> Path:
        ShellTools.log(f"== building {alg} (NODE_CNT={self.config.nodeCnt})")
        src = srcDir or self.paths.srcCopy(alg)
        self._copySource(src)
        self._configure(src / "config.h", self.config.defines(alg))
        for patch in SOURCE_PATCHES:
            self._applyPatch(src, patch)
        self._patchMakefile(src / "Makefile")
        (src / "obj").mkdir(exist_ok=True)
        ShellTools.run(["make", "deps"], cwd=src, check=False)
        logFile = src / "build.log"
        try:
            ShellTools.run(["make", f"-j{self.jobs}", "rundb", "runcl"], cwd=src, logFile=logFile)
        except RuntimeError:
            errs = [l for l in logFile.read_text(errors="replace").splitlines() if "error" in l or "undefined" in l]
            raise RuntimeError(f"BUILD FAILED: {alg} ({logFile})\n" + "\n".join(errs[:20]))
        out = outDir or self.paths.buildBin / alg
        out.mkdir(parents=True, exist_ok=True)
        for f in ("rundb", "runcl", "config.h"):
            shutil.copy2(src / f, out / f)
        ShellTools.log(f"   ok -> {out}")
        return out

    # --- helpers -------------------------------------------------------------------------------------------
    def _copySource(self, dst: Path):
        shutil.rmtree(dst, ignore_errors=True)
        top = self.paths.repo.resolve()

        def ignore(d: str, names: List[str]) -> List[str]:
            skip = {"obj", "rundb", "runcl", "build.log"}
            if Path(d).resolve() == top:
                skip |= {".git", "build"}   # build/ holds these drivers, not Deneva source
            return [n for n in names if n in skip]
        shutil.copytree(self.paths.repo, dst, ignore=ignore)

    @staticmethod
    def _configure(configH: Path, defines: Dict[str, str]):
        text = configH.read_text()
        for name, value in defines.items():
            pattern = re.compile(rf"^#define {re.escape(name)} .*$", re.M)
            if not pattern.search(text):
                raise RuntimeError(f"no '#define {name}' in {configH}")
            text = pattern.sub(lambda _: f"#define {name} {value}", text)
        configH.write_text(text)

    @staticmethod
    def _applyPatch(src: Path, patch: SourcePatch):
        path = src / patch.file
        text = path.read_text()
        if patch.old not in text:
            raise RuntimeError(f"patch '{patch.name}' no longer applies to {patch.file}")
        path.write_text(text.replace(patch.old, patch.new))

    def _patchMakefile(self, makefile: Path):
        p = self.paths
        text = makefile.read_text().replace(" -Werror", "")   # gcc 13 is much newer than this 2016 code
        text = re.sub(r"^JEMALLOC=.*$", f"JEMALLOC={p.prefix}", text, flags=re.M)
        text = re.sub(r"^NNMSG=.*$", f"NNMSG={p.prefix / 'lib'}", text, flags=re.M)
        extra = f" -I{p.deps / 'boostx/usr/include'} -I{p.prefix / 'include'} -I{p.prefix / 'shim'} -w -fpermissive"
        text = re.sub(r"^(CFLAGS=.*)$", lambda m: m.group(1) + extra, text, count=1, flags=re.M)
        makefile.write_text(text)

    def _buildNanomsg(self):
        lib = self.paths.prefix / "lib" / "libnanomsg.a"
        if lib.exists():
            return
        ShellTools.log("== building nanomsg 0.5-beta (static, hand-configured for Linux)")
        srcRoot = self.paths.deps / "nanomsg-0.5-beta"
        shutil.rmtree(srcRoot, ignore_errors=True)
        with tarfile.open(self.paths.deps / "nanomsg-0.5-beta.tar.gz") as t:
            t.extractall(self.paths.deps, filter="data")
        objDir = srcRoot / "obj"
        objDir.mkdir()
        sources = sorted((srcRoot / "src").rglob("*.c"))

        def compile(c: Path):
            obj = objDir / (str(c.relative_to(srcRoot / "src")).replace(os.sep, "_") + ".o")
            ShellTools.run(["gcc", "-O2", "-fPIC", "-w", *NANOMSG_DEFINES, "-c", str(c), "-o", str(obj)])
        with ThreadPoolExecutor(self.jobs) as pool:
            list(pool.map(compile, sources))
        lib.parent.mkdir(parents=True, exist_ok=True)
        ShellTools.run(["ar", "rcs", str(lib), *map(str, sorted(objDir.glob("*.o")))])
        inc = self.paths.prefix / "include" / "nanomsg"
        inc.mkdir(parents=True, exist_ok=True)
        for h in NANOMSG_HEADERS:
            shutil.copy2(srcRoot / "src" / h, inc / h)

    def _buildJemalloc(self):
        if (self.paths.prefix / "lib" / "libjemalloc.a").exists():
            return
        ShellTools.log("== building jemalloc 4.0.3 (je_ prefix, which Deneva calls)")
        srcRoot = self.paths.deps / "jemalloc-4.0.3"
        shutil.rmtree(srcRoot, ignore_errors=True)
        with tarfile.open(self.paths.deps / "jemalloc-4.0.3.tar.bz2") as t:
            t.extractall(self.paths.deps, filter="data")
        ShellTools.run(["./configure", f"--prefix={self.paths.prefix}", "--with-jemalloc-prefix=je_"], cwd=srcRoot)
        ShellTools.run(["make", f"-j{self.jobs}", "build_lib_static"], cwd=srcRoot)
        ShellTools.run(["make", "install_lib_static", "install_include"], cwd=srcRoot)
