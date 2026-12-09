import shutil
import tarfile
from dataclasses import replace
from pathlib import Path
from typing import Dict, List, Tuple

from tools.src.Config import BuildConfig, ConfigTools
from tools.src.DenevaBuild import DenevaBuilder
from tools.src.Settings import Paths
from tools.src.Shell import ShellTools


def variantDir(paths: Paths, workload: str, n: int, alg: str) -> Path:
    return paths.clusterBin / workload / f"n{n}" / alg


def buildVariants(paths: Paths, base: BuildConfig, workloads: List[str], nodeCounts: List[int], algs: List[str],
                  jobs: int):
    from ProdExperiments import BIN_BUILDS
    DenevaBuilder(paths, base, jobs).buildDeps()
    failed, total = [], 0
    for wl in workloads:
        realWl, delayTest = BIN_BUILDS[wl]
        wlAlgs, skipped = ConfigTools.split(algs, realWl)
        if skipped:
            ShellTools.log(f"-- workload {wl.upper()}: skipping {' '.join(skipped)} (YCSB only)")

        for n in nodeCounts:
            builder = DenevaBuilder(paths, replace(base, nodeCnt=n, workload=realWl.upper(),
                                                   networkDelayTest=delayTest), jobs)
            ShellTools.log(f"-- workload {wl.upper()}, NODE_CNT={n}" + (", NETWORK_DELAY_TEST" if delayTest else ""))
            for alg in wlAlgs:
                total += 1
                try:
                    builder.buildAlg(alg, outDir=variantDir(paths, wl, n, alg), srcDir=paths.work / f"src-aws-{alg}")
                except RuntimeError as err:   # keep going: one broken variant should not cost the other 71
                    ShellTools.log(str(err))
                    failed.append(f"{wl}/n{n}/{alg}")
    ShellTools.log(f"built {total - len(failed)}/{total} variants in {paths.clusterBin}")
    if failed:
        raise RuntimeError(f"{len(failed)} builds failed: {' '.join(failed)} (logs: <work>/src-aws-<ALG>/build.log)")


def builtVariants(paths: Paths) -> Dict[Tuple[str, int], List[str]]:
    out: Dict[Tuple[str, int], List[str]] = {}
    for d in sorted(paths.clusterBin.glob("*/n*/*/rundb")):
        alg, nDir, wl = d.parent.name, d.parent.parent.name, d.parent.parent.parent.name
        out.setdefault((wl, int(nDir[1:])), []).append(alg)
    return dict(sorted(out.items()))


# makeBundles: per-role tar.xz of stripped binaries (servers only need rundb, clients only runcl; ~1 MB each)
def makeBundles(paths: Paths) -> Dict[str, Path]:
    variants = builtVariants(paths)
    if not variants:
        raise RuntimeError(f"no builds in {paths.clusterBin}: run `build` first")
    stage = paths.work / "aws-stage"
    shutil.rmtree(stage, ignore_errors=True)
    bundles = {}
    for role, binary in (("server", "rundb"), ("client", "runcl")):
        root = stage / role
        for (wl, n), algs in variants.items():
            for alg in algs:
                src = variantDir(paths, wl, n, alg)
                dst = root / wl / f"n{n}" / alg
                dst.mkdir(parents=True)
                ShellTools.run(["strip", "-o", str(dst / binary), str(src / binary)])
                shutil.copy2(src / "config.h", dst / "config.h")
        out = stage / f"{role}.tar.xz"
        with tarfile.open(out, "w:xz") as t:
            for child in sorted(root.iterdir()):
                t.add(child, arcname=child.name)
        bundles[role] = out
    ShellTools.log("bundles: " + ", ".join(f"{r} {p.stat().st_size / 1e6:.1f} MB" for r, p in bundles.items())
        + " for " + ", ".join(f"{wl}/n{n}: {' '.join(a)}" for (wl, n), a in variants.items()))
    return bundles
