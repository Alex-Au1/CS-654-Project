#!/usr/bin/env python3
import shutil
import sys
from enum import Enum
from pathlib import Path

LOCAL_DIR = Path(__file__).resolve().parent
BUILD_DIR = LOCAL_DIR.parent                     # build/: holds the shared package tools/src
sys.path.insert(0, str(BUILD_DIR))
sys.path.insert(0, str(LOCAL_DIR))

from tools.src.ClockWatch import ClockWatchTools                                  
from tools.src.CommandBuilder import BaseCommandBuilder                           
from tools.src.Config import ALL_ALGS, KNOWN_ALGS, BuildConfig, CcAlg, ConfigTools             
from tools.src.DenevaBuild import DenevaBuilder, DepsFetcher                      
from tools.src.Experiments import EXPERIMENTS, ExperimentKind, Sweeper            
from tools.src.Results import ResultsTools                                        
from tools.src.Settings import Paths                                              
from tools.src.Shell import ShellTools                                            
from tools.src.SundialCompare import SundialCompareTools                          
from tools.src.AriaVerify import AriaVerifyTools                                  
from tools.src.BambooVerify import BambooVerifyTools                              
from tools.src.SundialVerify import SundialVerifyTools                            
from DockerCluster import DockerCli, DockerCluster, DockerDesktop                  


# Command: what the local driver should do (the positional command argument)
class Command(Enum):
    FetchDeps = "fetch-deps"        # download nanomsg, jemalloc, boost headers, iproute2 debs
    Build = "build"                 # build deps + static rundb/runcl per protocol (--algs)
    Image = "image"                 # build the offline deneva-node image (imports ubuntu:16.04 if missing)
    DockerStart = "docker-start"    # start Docker Desktop safely
    Up = "up"                       # create the 4 containers
    Down = "down"                   # remove the containers and network
    Status = "status"               # list the containers
    Trial = "trial"                 # one trial per --algs at --delay into results/<--name>
    Sweep = "sweep"                 # resumable paper sweeps (--exp, --values, --reps, --algs)
    Plot = "plot"                   # regenerate figures for --exp
    Table = "table"                 # median +- spread tables for --exp (also written to results/<exp>/table.md)
    CalvinCheck = "calvin-check"    # flag CALVIN runs with a runaway sequencer
    ClockWatch = "clock-watch"      # watch for wall-clock steps (--seconds, --thresh)
    SundialVerify = "sundial-verify"  # trial of the SUNDIAL_VERIFY build + offline serializability check
    SundialTable = "sundial-table"    # comparison table for results/<--name>/<config>_r<rep>/
    AriaVerify = "aria-verify"        # trial of the ARIA_VERIFY build + offline serializability check
    BambooVerify = "bamboo-verify"    # trial of the BB_VERIFY builds (--algs BAMBOO WOUND_WAIT) + offline check


EXP_CHOICES = [k.value for k in ExperimentKind] + ["all"]


# DriverCommandBuilder: the local driver's CLI (a command plus options)
class DriverCommandBuilder(BaseCommandBuilder):
    def __init__(self):
        super().__init__(__doc__)

    def parseArgs(self):
        self._args.command = Command(self._args.command)
        unknown = [a for a in self._args.algs if a not in KNOWN_ALGS]
        if unknown:
            self._argParser.error(f"unknown --algs {unknown}; choose from {' '.join(KNOWN_ALGS)}")
        _, unsupported = ConfigTools.split(self._args.algs, self._args.workload)
        if unsupported:   # e.g. BAMBOO / WOUND_WAIT hook only the YCSB benchmark
            self._argParser.error(f"--algs {' '.join(unsupported)} do not support --workload {self._args.workload} "
                                  f"(YCSB only); drop them or use --workload ycsb")

    def _addArguments(self):
        p = self._argParser
        p.add_argument("command", type=str, choices=[c.value for c in Command], help="what to run (see above)")
        p.add_argument("--algs", type=str, nargs="+", default=list(ALL_ALGS),
                       help="protocols (default: the paper's six; SUNDIAL, ARIA, BAMBOO and WOUND_WAIT are ours)")
        p.add_argument("--exp", type=str, choices=EXP_CHOICES, default="all", help="experiment for sweep/plot/table")
        p.add_argument("--values", type=str, nargs="+", default=None,
                       help="sweep values (delays in ms, thetas or update fractions); default: the paper set")
        p.add_argument("--reps", type=int, default=1, help="runs per point for sweep (default 1)")
        p.add_argument("--delay", type=str, default="0", help="server->server delay in ms for trial")
        p.add_argument("--name", type=str, default="manual", help="results subfolder for trial")
        p.add_argument("--extra", type=str, default="", help="extra Deneva runtime args for trial, e.g. '-zipf0.8'")
        p.add_argument("--timeout", type=int, default=600, help="per-trial timeout in seconds")
        p.add_argument("--jobs", type=int, default=12, help="parallel compile jobs")
        p.add_argument("--workload", type=str, choices=["ycsb", "tpcc", "pps"], default="ycsb",
                       help="build / trial / sundial-verify / aria-verify: compile-time workload; tpcc and pps binaries live in "
                            "bin/<ALG>_TPCC, bin/<ALG>_PPS (default ycsb = bin/<ALG>)")
        p.add_argument("--rows-per-part", type=int, default=BuildConfig.rowsPerPart, help="YCSB rows per partition")
        p.add_argument("--threads", type=int, default=BuildConfig.threadCnt, help="server worker threads")
        p.add_argument("--warmup", type=int, default=BuildConfig.warmupS, help="warm-up seconds")
        p.add_argument("--done", type=int, default=BuildConfig.doneS, help="measured seconds")
        p.add_argument("--work", type=str, default=str(Paths.work),
                       help="work dir for deps, source copies and built binaries (default ~/deneva-build)")
        p.add_argument("--data", type=str, default=str(Paths.data),
                       help="data dir holding image/, bin/ and results/ (default <project>/deneva-docker)")
        p.add_argument("--sundial-verify", action="store_true",
                       help=f"build: SUNDIAL with commit logging, into bin/{SundialVerifyTools.VERIFY_BIN} "
                            "(for sundial-verify)")
        p.add_argument("--aria-verify", action="store_true",
                       help=f"build: ARIA with access logging, into bin/{AriaVerifyTools.VERIFY_BIN} (for aria-verify)")
        p.add_argument("--bamboo-verify", action="store_true",
                       help=f"build: BAMBOO / WOUND_WAIT (--algs) with commit logging, into "
                            f"bin/{BambooVerifyTools.VERIFY_BIN}_<ALG> (for bamboo-verify)")
        p.add_argument("--seconds", type=float, default=600, help="clock-watch duration")
        p.add_argument("--thresh", type=float, default=0.2, help="clock-watch threshold in ms")


def bambooAlgs(algs):
    out = [a for a in algs if a in (CcAlg.Bamboo.value, CcAlg.WoundWait.value)]
    if not out:
        raise RuntimeError("--bamboo-verify / bamboo-verify need --algs BAMBOO and/or WOUND_WAIT")
    return out


# binFor: the bin/ folder of a build: <name> for YCSB, <name>_TPCC / <name>_PPS for the other workloads
def binFor(name: str, workload: str) -> str:
    return name if workload == "ycsb" else f"{name}_{workload.upper()}"


def experiments(exp: str):
    return [EXPERIMENTS[k] for k in ExperimentKind] if exp == "all" else [EXPERIMENTS[ExperimentKind(exp)]]


def main():
    args = DriverCommandBuilder().parse()
    cmd: Command = args.command
    paths = Paths(work=Path(args.work).expanduser(), data=Path(args.data).expanduser())

    if cmd == Command.FetchDeps:
        DepsFetcher(paths).fetch()
    elif cmd == Command.Build:
        cfg = BuildConfig(threadCnt=args.threads, rowsPerPart=args.rows_per_part, warmupS=args.warmup, doneS=args.done,
                          sundialVerify=args.sundial_verify, ariaVerify=args.aria_verify,
                          bambooVerify=args.bamboo_verify, workload=args.workload.upper())
        builder = DenevaBuilder(paths, cfg, args.jobs)
        if args.sundial_verify:
            builder.buildDeps()
            vb = binFor(SundialVerifyTools.VERIFY_BIN, args.workload)
            builder.buildAlg(CcAlg.Sundial.value, outDir=paths.buildBin / vb, srcDir=paths.srcCopy(vb))
        elif args.aria_verify:
            builder.buildDeps()
            vb = binFor(AriaVerifyTools.VERIFY_BIN, args.workload)
            builder.buildAlg(CcAlg.Aria.value, outDir=paths.buildBin / vb, srcDir=paths.srcCopy(vb))
        elif args.bamboo_verify:
            builder.buildDeps()
            for alg in bambooAlgs(args.algs):
                vb = BambooVerifyTools.verifyBin(alg)
                builder.buildAlg(alg, outDir=paths.buildBin / vb, srcDir=paths.srcCopy(vb))
        elif args.workload != "ycsb":
            builder.buildDeps()
            for alg in args.algs:
                b = binFor(alg, args.workload)
                builder.buildAlg(alg, outDir=paths.buildBin / b, srcDir=paths.srcCopy(b))
        else:
            builder.build(args.algs)
    elif cmd == Command.SundialTable:
        root = paths.results / args.name
        table = SundialCompareTools.markdown(SundialCompareTools.load(root))
        (root / "table.md").write_text(table + "\n")
        ShellTools.log(table)
    elif cmd == Command.ClockWatch:
        ClockWatchTools.watchClockSteps(args.seconds, args.thresh)
    elif cmd == Command.CalvinCheck:
        rows = ResultsTools.calvinRunaway(paths.results)
        for rel, batches, tput, bad in rows:
            cols = " ".join(f"{b:>9d}" for b in batches)
            ShellTools.log(f"{rel:45s} {cols} {tput:>7d}  {'RUNAWAY' if bad else 'OK'}")
        ShellTools.log(f"{sum(r[3] for r in rows)} runaway / {len(rows)} CALVIN runs")
    elif cmd in (Command.Plot, Command.Table):
        from tools.src.Plotting import PlottingTools
        fixed = ResultsTools.recountCalvin(paths.results)   # count each CALVIN txn once (idempotent)
        if fixed:
            ShellTools.log(f"CALVIN recount: {len(fixed)} rows now count each txn once")
        for e in experiments(args.exp):
            root = paths.results / e.kind.value
            if e.kind == ExperimentKind.NetDelay:
                if cmd == Command.Plot:
                    png = PlottingTools.plotNetDelay(root / "summary.csv", root / "fig9_netdelay.png")
                    ShellTools.log(f"wrote {png}")
                pts = ResultsTools.loadNetDelay(root / "summary.csv")
            else:
                prefix, scale, _, _ = PlottingTools.SWEEP_SPECS[e.kind]
                if cmd == Command.Plot:
                    fig = {ExperimentKind.Contention: "fig2_contention.png",
                           ExperimentKind.UpdateRate: "fig3_updaterate.png"}[e.kind]
                    ShellTools.log(f"wrote {PlottingTools.plotSweep(e.kind, root, root / fig)}")
                pts = ResultsTools.loadSweep(root, prefix)
            if cmd == Command.Table:
                table = ResultsTools.markdownTable(pts)
                (root / "table.md").write_text(table + "\n")
                ShellTools.log(f"### {e.kind.value}\n{table}")
    else:
        docker = DockerCli()
        if cmd == Command.DockerStart:
            DockerDesktop(docker, paths).start()
            return
        cluster = DockerCluster(docker, paths)
        if cmd == Command.Image:
            cluster.requireEngine()
            DockerDesktop(docker, paths).buildImage(cluster.nodes)
        elif cmd == Command.Up:
            cluster.up()
        elif cmd == Command.Down:
            cluster.down()
        elif cmd == Command.Status:
            ShellTools.log(cluster.status() or "(no deneva containers)")
        elif cmd == Command.Trial:
            cluster.requireEngine()
            cluster.syncBinaries()
            extra = args.extra.split()
            for alg in args.algs:
                res = cluster.runTrial(binFor(alg, args.workload), args.delay, args.name, extra, args.timeout)
                if res:
                    ShellTools.log(res.line())
        elif cmd == Command.SundialVerify:
            cluster.requireEngine()
            cluster.syncBinaries()
            logDir = paths.results / SundialVerifyTools.LOG_DIR
            shutil.rmtree(logDir, ignore_errors=True)
            res = cluster.runTrial(binFor(SundialVerifyTools.VERIFY_BIN, args.workload), args.delay, args.name,
                                   args.extra.split(), args.timeout)
            if res:
                ShellTools.log(res.line())
            report = SundialVerifyTools.check(logDir)
            ShellTools.log(report.text())
            if not report.ok:
                raise RuntimeError("serializability violations found")
        elif cmd == Command.AriaVerify:
            cluster.requireEngine()
            cluster.syncBinaries()
            logDir = paths.results / AriaVerifyTools.LOG_DIR
            shutil.rmtree(logDir, ignore_errors=True)
            res = cluster.runTrial(binFor(AriaVerifyTools.VERIFY_BIN, args.workload), args.delay, args.name,
                                   args.extra.split(), args.timeout)
            if res:
                ShellTools.log(res.line())
            report = AriaVerifyTools.check(logDir)
            ShellTools.log(report.text())
            if not report.ok:
                raise RuntimeError("serializability violations found")
        elif cmd == Command.BambooVerify:
            cluster.requireEngine()
            cluster.syncBinaries()
            failed = []
            for alg in bambooAlgs(args.algs):
                logDir = paths.results / BambooVerifyTools.LOG_DIR
                shutil.rmtree(logDir, ignore_errors=True)
                res = cluster.runTrial(BambooVerifyTools.verifyBin(alg), args.delay, args.name, args.extra.split(),
                                       args.timeout)
                if res:
                    ShellTools.log(res.line())
                report = BambooVerifyTools.check(logDir)
                ShellTools.log(f"[{alg}] " + report.text())
                if not report.ok:
                    failed.append(alg)
            if failed:
                raise RuntimeError(f"serializability violations found: {' '.join(failed)}")
        elif cmd == Command.Sweep:
            cluster.requireEngine()
            cluster.syncBinaries()
            sweeper = Sweeper(cluster, paths.results, args.timeout)
            for e in experiments(args.exp):
                sweeper.run(e, args.reps, args.values, args.algs)


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as err:
        ShellTools.die(str(err))
