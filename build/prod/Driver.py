#!/usr/bin/env python3
import re
import shutil
import sys
from enum import Enum
from pathlib import Path

PROD_DIR = Path(__file__).resolve().parent
BUILD_DIR = PROD_DIR.parent
sys.path.insert(0, str(BUILD_DIR))
sys.path.insert(0, str(PROD_DIR))

from tools.src.CommandBuilder import BaseCommandBuilder                   
from tools.src.Config import KNOWN_ALGS, ConfigTools
from tools.src.Experiments import ExperimentKind 
from tools.src.Results import ResultsTools
from tools.src.Shell import ShellTools 
from ProdConfig import (INSTANCE_TYPES, MAX_SERVERS, NODE_COUNTS, PROD_ALGS, WORKLOADS_ALL,
                        defaultRowsPerPart, defaultWhPerServer, ec2BuildConfig, makePlan, prodPaths)
from ProdExperiments import (DEFAULT_EXPS, NETDELAY_N, SCALING, WAN_N, WAN_RTT_MS, WORKLOADS, ProdExp, binDirOf,
                             calvinRunawayProd, estimateHours, loadScaling, plotMultiPart, plotScaling, plotWan,
                             rttTag, runProdSweep, scalingWorkloads, trialSeconds, wanTable, workloadOf)


# Command: what the AWS driver should do (the positional command argument)
class Command(Enum):
    Plan = "plan"
    Key = "key"
    Build = "build"
    Launch = "launch"
    Refresh = "refresh"
    Setup = "setup"
    Status = "status"
    Clock = "clock"
    Trial = "trial"
    Sweep = "sweep"
    Plot = "plot"
    Table = "table"
    CalvinCheck = "calvin-check"
    Terminate = "terminate"


EXP_CHOICES = [e.value for e in ProdExp] + ["all"]


# ProdCommandBuilder: the AWS driver's CLI (a command plus options)
class ProdCommandBuilder(BaseCommandBuilder):
    def __init__(self):
        super().__init__(__doc__)

    def parseArgs(self):
        a = self._args
        a.command = Command(a.command)
        unknown = [x for x in a.algs if x not in KNOWN_ALGS]
        if unknown:
            self._argParser.error(f"unknown --algs {unknown}; choose from {' '.join(KNOWN_ALGS)}")
        # protocol-only flags are compiled in only for their protocol (parser.cpp): any other binary asserts on them
        for flag, alg in (("-bbd", "BAMBOO"), ("-abs", "ARIA"), ("-aro", "ARIA"), ("-arf", "ARIA")):
            others = [x for x in a.algs if x != alg]
            if any(t.startswith(flag) for t in a.extra.split()) and others:
                self._argParser.error(f"--extra {flag}<..> only works with --algs {alg} (other binaries abort on "
                                      f"it); drop {' '.join(others)}")
        if a.command == Command.Trial:   # build / sweep skip such protocols per workload instead
            _, unsupported = ConfigTools.split(a.algs, a.workload)
            if unsupported:
                self._argParser.error(f"--algs {' '.join(unsupported)} do not support --workload {a.workload} "
                                      f"(YCSB only); drop them or use --workload ycsb")
        if a.instance_type not in INSTANCE_TYPES:
            self._argParser.error(f"unknown --instance-type; known: {' '.join(INSTANCE_TYPES)}")
        if not 1 <= a.size <= MAX_SERVERS or any(not 1 <= n <= MAX_SERVERS for n in a.nodes):
            self._argParser.error(f"--size and --nodes must be within 1..{MAX_SERVERS}")
        a.rows_per_part = a.rows_per_part or defaultRowsPerPart(INSTANCE_TYPES[a.instance_type])
        a.wh_per_server = a.wh_per_server or defaultWhPerServer(INSTANCE_TYPES[a.instance_type])

    def _addArguments(self):
        p = self._argParser
        p.add_argument("command", type=str, choices=[c.value for c in Command], help="what to run (see above)")
        g = p.add_argument_group("AWS")
        g.add_argument("--cluster", type=str, default="deneva", help="cluster name (tag Cluster=<name>)")
        g.add_argument("--region", type=str, default="us-east-1", help="AWS region (paper: US East)")
        g.add_argument("--az", type=str, default=None, help="availability zone (default: first one offering the type)")
        g.add_argument("--subnet", type=str, default=None, help="public subnet id (default: the default VPC's)")
        g.add_argument("--profile", type=str, default=None, help="AWS credentials profile (default chain otherwise)")
        g.add_argument("--instance-type", type=str, default="m6i.2xlarge", help="one type for every instance (default m6i.2xlarge: 32 GiB fits 8.4M rows)")
        g.add_argument("--size", type=int, default=MAX_SERVERS, help="servers to launch; clients match (max 8)")
        g.add_argument("--ami", type=str, default=None, help="AMI id (default: latest Ubuntu 24.04 via SSM)")
        g.add_argument("--key-name", type=str, default="deneva-repro", help="EC2 key pair name")
        g.add_argument("--key-file", type=str, default="~/.ssh/deneva-repro",
                       help="private key in WSL (chmod 600); `key` imports <key-file>.pub")
        g.add_argument("--ssh-cidr", type=str, default=None, help="SSH source CIDR (default: your public IP/32)")
        g.add_argument("--max-hours", type=float, default=16, help="instances shut down (terminate) after this")
        g.add_argument("--price", type=float, default=None, help="USD per instance-hour for plan (overrides estimate)")
        g.add_argument("--live", action="store_true", help="plan: read the price and vCPU quota from AWS (read-only)")
        g.add_argument("--keep-network", action="store_true", help="terminate: keep security/placement groups")
        g.add_argument("--yes", action="store_true", help="confirm launch / key / terminate")
        e = p.add_argument_group("experiments")
        e.add_argument("--algs", type=str, nargs="+", default=list(PROD_ALGS),
                       help=f"protocols (default: {' '.join(PROD_ALGS)}; list every protocol to run, e.g. with TIMESTAMP MVCC for the paper's six)")
        e.add_argument("--exp", type=str, choices=EXP_CHOICES, default="all", help="experiment for sweep/plot/table/plan")
        e.add_argument("--nodes", type=int, nargs="+", default=list(NODE_COUNTS),
                       help="server counts to build / sweep (default 1 2 4 8); trial uses the first")
        e.add_argument("--values", type=str, nargs="+", default=None,
                       help="sweep values: scalability " + " ".join(WORKLOADS) + "; tpcc payment neworder; pps mix;\n"
                       "contention thetas; updaterate fractions; multipart partitions per txn (1 2 4 6 8)")
        e.add_argument("--reps", type=int, default=1, help="runs per point (paper: 5, min/max dropped)")
        e.add_argument("--no-pack", action="store_true",
                       help="scalability: run node counts one after another instead of n=1,2,4 side by side")
        e.add_argument("--workload", type=str, choices=WORKLOADS_ALL, default="ycsb", help="trial: which build")
        e.add_argument("--extra", type=str, default="",
                       help="trial / sweep: extra Deneva args, e.g. '-zipf0.6 -tw0.5' or '-bbd0.5' (write --extra=-x);\n"
                       "sweep / plot / table / calvin-check use results/extra_<args>/ when it is set")
        e.add_argument("--name", type=str, default="manual", help="trial: results subfolder")
        e.add_argument("--timeout", type=int, default=900, help="per-trial timeout in seconds")
        e.add_argument("--wan-rtt-ms", type=float, default=WAN_RTT_MS,
                       help=f"wan: emulated round trip between the two regions (default {WAN_RTT_MS:g}, ~Virginia <-> California)")
        b = p.add_argument_group("build")
        b.add_argument("--rows-per-part", type=int, default=None,
                       help="YCSB rows per partition (default: fits the instance type; paper 16,777,216)")
        b.add_argument("--wh-per-server", type=int, default=None,
                       help="TPC-C warehouses per server (runtime -wh; default 128 if it fits, as in the paper)")
        b.add_argument("--threads", type=int, default=4, help="server worker threads (paper 4)")
        b.add_argument("--warmup", type=int, default=60, help="warm-up seconds (paper 60)")
        b.add_argument("--done", type=int, default=60, help="measured seconds (paper 60)")
        b.add_argument("--jobs", type=int, default=12, help="parallel compile jobs")
        b.add_argument("--work", type=str, default=None, help="work dir (default ~/deneva-build, shares deps)")
        b.add_argument("--data", type=str, default=None,
                       help="data dir for bin/, results/, inventory (default <project>/deneva-aws)")


def prodExps(exp: str):
    return list(DEFAULT_EXPS) if exp == "all" else [ProdExp(exp)]   # all = everything but netdelay


def extraTag(extra: str) -> str:
    """results subfolder for sweep --extra, e.g. '-bbd0.5' -> 'extra_bbd0.5', '-zipf0.6 -tw0.5' -> 'extra_zipf0.6_tw0.5'"""
    return "extra_" + re.sub(r"[^A-Za-z0-9.]+", "_", extra.strip()).strip("_")


class Ctx:
    def __init__(self, args):
        self.args = args
        self.paths = prodPaths(Path(args.work).expanduser() if args.work else None,
                               Path(args.data).expanduser() if args.data else None)
        self.keyFile = Path(args.key_file).expanduser()
        self.invPath = self.paths.data / f"inventory-{args.cluster}.json"
        self.knownHosts = self.paths.data / f"known_hosts-{args.cluster}"
        # results root: sweeps with --extra get their own tree, so they neither mix with the default runs nor are
        # skipped by the resume check (summary.csv rows are keyed by alg / delay / rep only). trial keeps --name.
        self.results = self.paths.results
        if args.extra.strip() and args.command != Command.Trial:
            self.results = self.paths.results / extraTag(args.extra)

    def setupFor(self, workload: str) -> str:
        a = self.args
        data = {"ycsb": f"{a.rows_per_part:,} rows/partition", "tpcc": f"{a.wh_per_server} warehouses/server",
                "pps": "PPS"}[workload]
        return f"Deneva {workload.upper()} on EC2 {a.instance_type}, {data}, {a.threads} worker threads"

    def provisioner(self):
        from Ec2 import Ec2Provisioner
        return Ec2Provisioner(self.args.cluster, self.args.region, self.args.profile)

    def inventory(self):
        from Ec2 import Inventory
        return Inventory.load(self.invPath)

    def ssh(self):
        from AwsCluster import Ssh
        if not self.keyFile.exists():
            raise RuntimeError(f"no private key at {self.keyFile} (--key-file)")
        if self.keyFile.stat().st_mode & 0o077:
            raise RuntimeError(f"{self.keyFile} is readable by others; ssh refuses it: chmod 600 {self.keyFile} "
                               "(keep it on the WSL filesystem, not /mnt/c)")
        return Ssh(self.keyFile, self.knownHosts, self.paths.work / "ssh-cm")

    def view(self, inv, ssh, n: int, offset: int = 0, workload: str = "ycsb"):
        from AwsCluster import AwsCluster
        return AwsCluster(inv, ssh, self.results, n, offset, workload)

    def nodesFor(self, size: int):
        keep = sorted({n for n in self.args.nodes if n <= size})
        dropped = sorted(set(self.args.nodes) - set(keep))
        if dropped:
            ShellTools.log(f"note: skipping --nodes {dropped}: the cluster has {size} servers")
        if not keep:
            raise RuntimeError("no --nodes fit the cluster")
        return keep


def cmdPlan(c: Ctx):
    a = c.args
    nodes = sorted({n for n in a.nodes if n <= a.size})
    def trialS(e):
        return trialSeconds(e, a.rows_per_part, a.wh_per_server, a.warmup, a.done)
    hours, lines = estimateHours(prodExps(a.exp), nodes, a.size, a.algs, a.reps, not a.no_pack, trialS)
    live = None
    if a.live:
        prov = c.provisioner()
        live = prov.livePrice(a.instance_type)
        quota = prov.vcpuQuota()
        need = 2 * a.size * INSTANCE_TYPES[a.instance_type].vcpus
        if quota is not None:
            verdict = "OK" if quota >= need else "TOO LOW: request an increase first"
            ShellTools.log(f"vCPU quota    : {quota:g} available vs {need} needed -> {verdict}")
        ShellTools.log(f"ubuntu AMI    : {prov.latestUbuntuAmi()} (latest 24.04 in {a.region})")
    plan = makePlan(a.instance_type, a.size, hours, a.rows_per_part, a.price, live, a.wh_per_server)
    ShellTools.log(plan.text())
    ShellTools.log(f"trials        : {a.warmup} s warm-up + {a.done} s measured + load/overhead, "
        f"{len(a.algs)} protocols, {a.reps} rep(s)")
    for line in lines:
        ShellTools.log("  " + line)
    if hours > a.max_hours:
        ShellTools.log(f"WARNING: estimate {hours:.1f} h exceeds --max-hours {a.max_hours}: "
                       "instances would shut down mid-sweep")
    if any(n > a.size for n in a.nodes):
        ShellTools.log(f"note: --nodes above --size {a.size} are ignored")


def cmdKey(c: Ctx):
    pub = Path(str(c.keyFile) + ".pub")
    if not pub.exists():
        raise RuntimeError(f"no {pub}; create the key in WSL first:\n  ssh-keygen -t ed25519 -N '' -f {c.keyFile}")
    if not c.args.yes:
        ShellTools.log(f"would import {pub} as EC2 key pair '{c.args.key_name}' in {c.args.region}; add --yes")
        return
    c.provisioner().ensureKeyPair(c.args.key_name, pub)


def cmdLaunch(c: Ctx):
    a = c.args
    cmdPlan(c)
    if not a.yes:
        ShellTools.log(f"\nlaunch would create: placement group, security group (SSH from "
            f"{a.ssh_cidr or 'your public IP/32'}, all traffic in-group) and {2 * a.size} x {a.instance_type} "
            f"in {a.region}. Billing starts at launch. Re-run with --yes to do it.")
        return
    c.ssh()   # validate the key file before paying for anything
    from Ec2 import myPublicCidr
    prov = c.provisioner()
    need = 2 * a.size * INSTANCE_TYPES[a.instance_type].vcpus
    quota = prov.vcpuQuota()
    if quota is not None and quota < need:
        raise RuntimeError(f"vCPU quota {quota:g} < {need} needed; request an increase (quota {need}) first")
    cidr = a.ssh_cidr or myPublicCidr()
    c.knownHosts.unlink(missing_ok=True)   # fresh instances reuse old IPs with new host keys
    inv = prov.launch(a.instance_type, a.size, a.key_name, str(c.keyFile), cidr, a.ami, a.az, a.subnet, a.max_hours)
    inv.save(c.invPath)
    ShellTools.log(f"inventory -> {c.invPath}")
    for h in inv.hosts():
        ShellTools.log(f"  {h.name:4s} {h.instanceId} public {h.publicIp:15s} private {h.privateIp}")
    ShellTools.log("next: setup (billing has started; terminate --yes when done)")


def cmdRefresh(c: Ctx):
    inv = c.provisioner().discover(str(c.keyFile))
    inv.save(c.invPath)
    for h in inv.hosts():
        ShellTools.log(f"  {h.name:4s} {h.instanceId} {h.state:10s} public {h.publicIp:15s} private {h.privateIp}")
    ShellTools.log(f"{len(inv.servers)} servers + {len(inv.clients)} clients -> {c.invPath}")


def cmdSetup(c: Ctx):
    from AwsCluster import clockReport, deployBinaries
    from ProdBuild import makeBundles
    inv, ssh = c.inventory(), c.ssh()
    ssh.waitReady(inv.hosts())
    deployBinaries(inv, ssh, makeBundles(c.paths))
    ShellTools.log(clockReport(inv, ssh))


def cmdTerminate(c: Ctx):
    a = c.args
    prov = c.provisioner()
    live = prov.describe()
    ShellTools.log(f"cluster {a.cluster} in {a.region}: {len(live)} live instances "
        + " ".join(f"{i['InstanceId']}({i['State']['Name']})" for i in live))
    if not a.yes:
        ShellTools.log("re-run with --yes to terminate them" + ("" if a.keep_network else
                                                     " and delete the security and placement groups"))
        return
    prov.terminate(a.keep_network)
    c.invPath.unlink(missing_ok=True)
    c.knownHosts.unlink(missing_ok=True)
    shutil.rmtree(c.paths.work / "ssh-cm", ignore_errors=True)
    ShellTools.log("terminated; check the EC2 console (all regions) if in doubt")


def cmdPlotTable(c: Ctx, plot: bool):
    from tools.src.Results import ResultsTools
    root = c.results
    fixed = ResultsTools.recountCalvin(root)   # CALVIN rows written before the count-once fix (2026-12-07)
    if fixed:
        ShellTools.log(f"CALVIN recount: {len(fixed)} rows now count each txn once "
                       f"(e.g. {fixed[0][0]}: {fixed[0][1]:,.0f} -> {fixed[0][2]:,.0f} txn/s)")
    for e in prodExps(c.args.exp):
        setup = c.setupFor(workloadOf(e))
        if e == ProdExp.Wan:   # paper Table 2: results/prod/n2/wan/rtt<ms>/summary.csv vs scalability/medium/n2
            rtt = c.args.wan_rtt_ms
            sub = root / f"n{WAN_N}" / e.value
            if plot:
                png = plotWan(root, rtt, sub / f"table2_wan_rtt{rttTag(rtt)}.png", setup)
                ShellTools.log(f"wrote {png}" if png else f"{e.value}: no results yet, nothing plotted")
            else:
                text = wanTable(root, rtt)
                if text:
                    sub.mkdir(parents=True, exist_ok=True)
                    (sub / f"table2_wan_rtt{rttTag(rtt)}.md").write_text(text + "\n")
                    ShellTools.log(f"### {e.value} ({rtt:g} ms RTT)\n{text}")
                else:
                    ShellTools.log(f"{e.value}: no results yet")
            continue
        if e == ProdExp.NetDelay:   # paper Fig 9: results/prod/n2/netdelay/summary.csv
            from tools.src.Plotting import PlottingTools
            sub = root / f"n{NETDELAY_N}" / e.value
            csvPath = sub / "summary.csv"
            if not csvPath.exists():
                ShellTools.log(f"{e.value}: no results yet")
                continue
            if plot:
                png = PlottingTools.plotNetDelay(csvPath, sub / "fig9_netdelay.png",
                                                 f"{setup}, {NETDELAY_N} servers + {NETDELAY_N} clients")
                ShellTools.log(f"wrote {png}")
            else:
                text = ResultsTools.markdownTable(ResultsTools.loadNetDelay(csvPath))
                (sub / "table.md").write_text(text + "\n")
                ShellTools.log(f"### {e.value} (x = delay ms)\n{text}")
            continue
        if e in SCALING:
            if plot:
                fig = {ProdExp.Scalability: "fig5_scalability.png", ProdExp.Tpcc: "fig10_tpcc.png",
                       ProdExp.Pps: "fig11_pps.png"}[e]
                png = plotScaling(root, e, root / e.value / fig, setup, c.args.wh_per_server)
                ShellTools.log(f"wrote {png}" if png else f"{e.value}: no results yet, nothing plotted")
                if e == ProdExp.Scalability:   # paper Figs 6-8 (time breakdown, 99%ile latency, latency breakdown)
                    from tools.src.Breakdown import plotBreakdowns
                    pngs, md = plotBreakdowns(root / e.value, root / e.value, setup)
                    for p in pngs:
                        ShellTools.log(f"wrote {p}")
                    if md:
                        (root / e.value / "breakdown-table.md").write_text(md)
            parts = []
            for w in scalingWorkloads(e, 1, c.args.wh_per_server):
                pts = loadScaling(root, e, w)
                if pts:
                    parts.append(f"#### {w} (x = server nodes)\n{ResultsTools.markdownTable(pts)}")
            text = "\n\n".join(parts)
            out = root / e.value / "table.md"
        else:
            text = ""
            for nDir in sorted(root.glob("n*/")):
                sub = nDir / e.value
                if not sub.is_dir():
                    continue
                if e == ProdExp.MultiPart:
                    prefix = "p"
                    if plot:
                        png = plotMultiPart(nDir, sub / "fig4_multipart.png", setup)
                        ShellTools.log(f"wrote {png}" if png else f"{nDir.name}/multipart: no results yet")
                else:
                    from tools.src.Plotting import PlottingTools
                    kind = ExperimentKind(e.value)
                    prefix = PlottingTools.SWEEP_SPECS[kind][0]
                    if plot:
                        fig = {"contention": "fig2_contention.png", "updaterate": "fig3_updaterate.png"}[e.value]
                        png = PlottingTools.plotSweep(kind, sub, sub / fig, f"{setup}, {nDir.name[1:]} servers")
                        ShellTools.log(f"wrote {png}")
                text += f"#### {nDir.name}\n{ResultsTools.markdownTable(ResultsTools.loadSweep(sub, prefix))}\n"
            out = root / f"{e.value}-table.md"
        if not plot and text:
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(text + "\n")
            ShellTools.log(f"### {e.value}\n{text}")


def main():
    args = ProdCommandBuilder().parse()
    c = Ctx(args)
    cmd: Command = args.command
    if cmd == Command.Plan:
        cmdPlan(c)
    elif cmd == Command.Key:
        cmdKey(c)
    elif cmd == Command.Build:
        from ProdBuild import buildVariants
        cfg = ec2BuildConfig(1, args.rows_per_part, args.threads, args.warmup, args.done,
                             coreCnt=INSTANCE_TYPES[args.instance_type].vcpus)
        exps = prodExps(args.exp)
        wls = [w for w in WORKLOADS_ALL if w in {binDirOf(e) for e in exps}]
        if wls:
            buildVariants(c.paths, cfg, wls, sorted(set(args.nodes)), args.algs, args.jobs)
        if ProdExp.NetDelay in exps:   # its own folder, and only the one cluster size it runs at
            buildVariants(c.paths, cfg, [binDirOf(ProdExp.NetDelay)], [NETDELAY_N], args.algs, args.jobs)
    elif cmd == Command.Launch:
        cmdLaunch(c)
    elif cmd == Command.Refresh:
        cmdRefresh(c)
    elif cmd == Command.Setup:
        cmdSetup(c)
    elif cmd == Command.Terminate:
        cmdTerminate(c)
    elif cmd in (Command.Plot, Command.Table):
        cmdPlotTable(c, cmd == Command.Plot)
    elif cmd == Command.CalvinCheck:
        rows = calvinRunawayProd(c.results)
        for rel, batches, tput, bad in rows:
            ShellTools.log(f"{rel:50s} max_batches {max(batches):>9d} tput {tput:>8d}  {'RUNAWAY' if bad else 'OK'}")
        ShellTools.log(f"{sum(r[3] for r in rows)} runaway / {len(rows)} CALVIN runs")
    else:
        from AwsCluster import clockReport
        inv, ssh = c.inventory(), c.ssh()
        if cmd == Command.Status:
            ShellTools.log(c.view(inv, ssh, inv.size).status())
        elif cmd == Command.Clock:
            ShellTools.log(clockReport(inv, ssh))
        elif cmd == Command.Trial:
            view = c.view(inv, ssh, args.nodes[0], 0, args.workload)
            view.up()
            for alg in args.algs:
                res = view.runTrial(alg, "0", f"{args.name}/{args.workload}/n{view.n}", args.extra.split(),
                                    args.timeout)
                if res:
                    ShellTools.log(res.line())
        elif cmd == Command.Sweep:
            nodes = c.nodesFor(inv.size)
            for e in prodExps(args.exp):
                runProdSweep(e, lambda n, off, wl: c.view(inv, ssh, n, off, wl), c.results, nodes,
                             inv.size, args.reps, args.values, args.algs, not args.no_pack, args.timeout,
                             args.wh_per_server, args.extra.split(), args.wan_rtt_ms)


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as err:
        ShellTools.die(str(err))
    except KeyboardInterrupt:
        ShellTools.die("interrupted (instances keep running and billing: terminate --yes when done)")
