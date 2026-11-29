#!/usr/bin/env python3
"""AWS (EC2) driver for the Deneva reproduction: up to 8 servers + 8 clients of one instance type, one AZ, one
cluster placement group, one AMI (Ubuntu 24.04). Builds run locally in WSL; instances only run static binaries.

Run inside WSL with the venv (boto3 for AWS calls, matplotlib for plots):
    ~/deneva-build/venv/bin/pip install boto3          # once
    ~/deneva-build/venv/bin/python build/prod/Driver.py <command> [options]

Commands (only launch, key and terminate create or delete AWS resources, and they need --yes):
    plan           cluster, memory, time and cost estimate for --exp (--live: confirm price + vCPU quota with AWS)
    key            import --key-file's .pub as EC2 key pair --key-name (--yes)
    build          build rundb/runcl per workload of --exp x --nodes x --algs into <data>/bin/<wl>/n<N>/<ALG>
    launch         create placement group, security group and 2 x --size instances (--yes)
    refresh        rediscover the cluster by tags and rewrite the inventory
    setup          wait for SSH, upload the binaries, show clock sync
    status / clock per-instance load and memory / chrony source and offset
    trial          one trial per --algs on the first --nodes servers + clients (--workload, --extra, --name)
    sweep          resumable --exp sweeps: scalability / tpcc / pps over --nodes (paper Fig 5-8, 10, 11);
                   contention / updaterate / multipart at the largest --nodes (paper Fig 2, 3, 4)
    plot / table   figures / median +- spread tables
    calvin-check   flag CALVIN runs with a runaway sequencer
    terminate      terminate the instances, then delete the security and placement groups (--yes)

Typical flow: plan --live, build, key --yes, launch --yes, setup, sweep --exp all, plot, table, terminate --yes.
Instances also shut themselves down (= terminate) after --max-hours as a safety net.
"""
import shutil
import sys
from enum import Enum
from pathlib import Path

PROD_DIR = Path(__file__).resolve().parent
BUILD_DIR = PROD_DIR.parent                     # build/: holds the shared package tools/src
sys.path.insert(0, str(BUILD_DIR))
sys.path.insert(0, str(PROD_DIR))

from tools.src.CommandBuilder import BaseCommandBuilder                                   # noqa: E402
from tools.src.Config import ALL_ALGS                                                     # noqa: E402
from tools.src.Experiments import ExperimentKind                                          # noqa: E402
from tools.src.Results import ResultsTools                                                # noqa: E402
from tools.src.Shell import ShellTools                                                    # noqa: E402
from ProdConfig import (INSTANCE_TYPES, MAX_SERVERS, NODE_COUNTS, WORKLOADS_ALL,           # noqa: E402
                        defaultRowsPerPart, defaultWhPerServer, ec2BuildConfig, makePlan, prodPaths)
from ProdExperiments import (SCALING, WORKLOADS, ProdExp, calvinRunawayProd, estimateHours,  # noqa: E402
                             loadScaling, plotMultiPart, plotScaling, runProdSweep, scalingWorkloads,
                             trialSeconds, workloadOf)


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
        unknown = [x for x in a.algs if x not in ALL_ALGS]
        if unknown:
            self._argParser.error(f"unknown --algs {unknown}; choose from {' '.join(ALL_ALGS)}")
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
        g.add_argument("--max-hours", type=float, default=12, help="instances shut down (terminate) after this")
        g.add_argument("--price", type=float, default=None, help="USD per instance-hour for plan (overrides estimate)")
        g.add_argument("--live", action="store_true", help="plan: read the price and vCPU quota from AWS (read-only)")
        g.add_argument("--keep-network", action="store_true", help="terminate: keep security/placement groups")
        g.add_argument("--yes", action="store_true", help="confirm launch / key / terminate")
        e = p.add_argument_group("experiments")
        e.add_argument("--algs", type=str, nargs="+", default=list(ALL_ALGS), help="protocols (default: all six)")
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
        e.add_argument("--extra", type=str, default="", help="trial: extra Deneva args, e.g. '-zipf0.6 -tw0.5'")
        e.add_argument("--name", type=str, default="manual", help="trial: results subfolder")
        e.add_argument("--timeout", type=int, default=900, help="per-trial timeout in seconds")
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
    return list(ProdExp) if exp == "all" else [ProdExp(exp)]


class Ctx:
    def __init__(self, args):
        self.args = args
        self.paths = prodPaths(Path(args.work).expanduser() if args.work else None,
                               Path(args.data).expanduser() if args.data else None)
        self.keyFile = Path(args.key_file).expanduser()
        self.invPath = self.paths.data / f"inventory-{args.cluster}.json"
        self.knownHosts = self.paths.data / f"known_hosts-{args.cluster}"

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
        return AwsCluster(inv, ssh, self.paths.results, n, offset, workload)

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
    hours, lines = estimateHours(prodExps(a.exp), nodes, a.size, len(a.algs), a.reps, not a.no_pack, trialS)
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
    root = c.paths.results
    for e in prodExps(c.args.exp):
        setup = c.setupFor(workloadOf(e))
        if e in SCALING:
            if plot:
                fig = {ProdExp.Scalability: "fig5_scalability.png", ProdExp.Tpcc: "fig10_tpcc.png",
                       ProdExp.Pps: "fig11_pps.png"}[e]
                (root / e.value).mkdir(parents=True, exist_ok=True)
                ShellTools.log(f"wrote {plotScaling(root, e, root / e.value / fig, setup, c.args.wh_per_server)}")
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
                        ShellTools.log(f"wrote {plotMultiPart(nDir, sub / 'fig4_multipart.png', setup)}")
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
        wls = [w for w in WORKLOADS_ALL if w in {workloadOf(e) for e in prodExps(args.exp)}]
        buildVariants(c.paths, cfg, wls, sorted(set(args.nodes)), args.algs, args.jobs)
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
        rows = calvinRunawayProd(c.paths.results)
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
                runProdSweep(e, lambda n, off, wl: c.view(inv, ssh, n, off, wl), c.paths.results, nodes,
                             inv.size, args.reps, args.values, args.algs, not args.no_pack, args.timeout,
                             args.wh_per_server)


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as err:
        ShellTools.die(str(err))
    except KeyboardInterrupt:
        ShellTools.die("interrupted (instances keep running and billing: terminate --yes when done)")
