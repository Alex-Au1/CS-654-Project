"""Settings for the AWS (EC2) deployment: instance catalogue, paper-like build config, paths and the cost planner."""
import os
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Dict, List, Optional

from tools.src.Config import BuildConfig
from tools.src.Settings import REPO_ROOT, Paths

PROJECT_TAG = "deneva-repro"          # every AWS resource gets Project=<this> plus Cluster=<name>
MAX_SERVERS = 8                       # the user's cap: up to 8 servers + 8 clients
NODE_COUNTS = [1, 2, 4, 8]            # server counts for the scalability experiment (paper Fig 5-8 go to 64)
REMOTE_ROOT = os.environ.get("DENEVA_REMOTE_ROOT", "/home/ubuntu/deneva")   # on each instance: bin/, v<n>o<off>/, results/ (env override is for offline tests)
SSH_USER = "ubuntu"
AMI_SSM_PARAM = "/aws/service/canonical/ubuntu/server/24.04/stable/current/amd64/hvm/ebs-gp3/ami-id"
BYTES_PER_ROW = 1750                  # measured locally: ~3.5 GB server RSS for 2,097,152 rows (incl. index)
BASE_MEM_GB = 1.5                     # process + message buffers + OS headroom
TPCC_BASE_MB = 3200                   # measured locally (NODE_CNT=1): 4.8 GB RSS at 16 warehouses, 6.5 GB at 32
TPCC_MB_PER_WH = 106                  #   -> ~106 MB per warehouse on a ~3.1 GB base
TPCC_GROWTH_GB = 2.0                  # neworder inserts orders/order lines during the 120 s run
PAPER_WH_PER_SERVER = 128             # paper Fig 10: 128 warehouses per server
PPS_MEM_GB = 1.5                      # measured locally: 1.2 GB RSS
WORKLOADS_ALL = ["ycsb", "tpcc", "pps"]   # compile-time WORKLOAD values (lower case in paths)
VCPU_QUOTA_CODE = "L-1216C47A"        # Running On-Demand Standard (A, C, D, H, I, M, R, T, Z) instances, in vCPUs


# InstanceType: what the planner needs about an EC2 type. Prices are us-east-1 Linux on-demand figures known at
# the time of writing and are NOT confirmed: use `plan --live` (AWS Pricing API) or --price before launching.
@dataclass(frozen=True)
class InstanceType:
    name: str
    vcpus: int
    memGiB: int
    usdPerHour: float


INSTANCE_TYPES: Dict[str, InstanceType] = {t.name: t for t in [
    InstanceType("c6i.2xlarge", 8, 16, 0.34),
    InstanceType("c6i.4xlarge", 16, 32, 0.68),
    InstanceType("c5.2xlarge", 8, 16, 0.34),
    InstanceType("c7i.2xlarge", 8, 16, 0.357),
    InstanceType("m6i.2xlarge", 8, 32, 0.384),
    InstanceType("m5.2xlarge", 8, 32, 0.384),
    InstanceType("m4.2xlarge", 8, 32, 0.40),    # the paper's type (previous generation)
    InstanceType("r6i.2xlarge", 8, 64, 0.504),
]}

REGION_LOCATIONS = {   # Pricing API "location" names
    "us-east-1": "US East (N. Virginia)", "us-east-2": "US East (Ohio)", "us-west-1": "US West (N. California)",
    "us-west-2": "US West (Oregon)", "ca-central-1": "Canada (Central)", "eu-west-1": "EU (Ireland)",
    "eu-central-1": "EU (Frankfurt)",
}


def ec2BuildConfig(nodeCnt: int, rowsPerPart: int, threadCnt: int = 4, warmupS: int = 60, doneS: int = 60,
                   coreCnt: int = 8, workload: str = "ycsb") -> BuildConfig:
    """The paper's EC2 setup (Harding et al. Sec 4): 4 worker + 4 input + 4 output threads per server, clients with
    4 / 2 / 2, 10k txns in flight per server, 60 s warm-up + 60 s measured. Servers pin worker threads
    (SET_AFFINITY, upstream default). ENVIRONMENT_EC2 stays false: it binds to "eth0", but Ubuntu 24.04 names the
    NIC ens5, so nodes bind to their ifconfig.txt private IP instead. No delay experiment on AWS, so the
    NETWORK_DELAY_TEST path is compiled out (as in the paper's scalability runs)."""
    return BuildConfig(nodeCnt=nodeCnt, threadCnt=threadCnt, clientThreadCnt=4, clientRemThreadCnt=2,
                       clientSendThreadCnt=2, coreCnt=coreCnt, rowsPerPart=rowsPerPart, maxTxnInFlight=10000,
                       warmupS=warmupS, doneS=doneS, setAffinity=True, environmentEc2=False,
                       networkDelayTest=False, workload=workload.upper())


def defaultRowsPerPart(itype: InstanceType) -> int:
    """Largest power of two of rows per partition that fits in ~75% of the instance's memory.
    The paper used 16.7M (2^24) on 32 GB m4.2xlarge; a 16 GiB c6i.2xlarge fits 4,194,304 (2^22)."""
    budget = (itype.memGiB * 0.75 - BASE_MEM_GB) * 2**30
    rows = 1 << 20
    while rows * 2 * BYTES_PER_ROW <= budget and rows < (1 << 24):
        rows *= 2
    return rows


def serverMemGiB(rowsPerPart: int) -> float:
    return rowsPerPart * BYTES_PER_ROW / 2**30 + BASE_MEM_GB


def tpccMemGiB(whPerServer: int) -> float:
    return (TPCC_BASE_MB + TPCC_MB_PER_WH * whPerServer) / 1024 + TPCC_GROWTH_GB


def defaultWhPerServer(itype: InstanceType) -> int:
    """The paper's 128 warehouses per server if they fit in ~85% of memory (32 GiB: ~17 GiB), else fewer."""
    for wh in (PAPER_WH_PER_SERVER, 96, 64, 32, 16):
        if tpccMemGiB(wh) <= 0.85 * itype.memGiB:
            return wh
    return 4


def prodPaths(work: Optional[Path] = None, data: Optional[Path] = None) -> Paths:
    """deps/prefix are shared with the local build (~/deneva-build); binaries, inventory and results live in
    <project>/deneva-aws (bin/<workload>/n<N>/<ALG>/, results/, inventory-<cluster>.json)."""
    p = Paths()
    return Paths(work=work or p.work, data=data or REPO_ROOT.parent / "deneva-aws")


# Plan: what a launch would create and roughly what it costs (instance-hours only; in-AZ traffic over private IPs
# is free, an 8 GB gp3 root volume is ~$0.0009/hour per instance).
@dataclass
class Plan:
    itype: InstanceType
    size: int                       # servers = clients = size
    price: float
    hours: float
    rowsPerPart: int
    whPerServer: int = PAPER_WH_PER_SERVER
    notes: List[str] = field(default_factory=list)

    @property
    def instances(self) -> int:
        return 2 * self.size

    @property
    def costPerHour(self) -> float:
        return self.instances * self.price

    def text(self) -> str:
        mem = serverMemGiB(self.rowsPerPart)
        lines = [
            f"cluster       : {self.size} servers + {self.size} clients = {self.instances} x {self.itype.name} "
            f"({self.itype.vcpus} vCPU, {self.itype.memGiB} GiB), one AZ, cluster placement group, one AMI",
            f"vCPUs needed  : {self.instances * self.itype.vcpus} (On-Demand Standard quota {VCPU_QUOTA_CODE})",
            f"price         : ${self.price:.4f}/instance-hour -> ${self.costPerHour:.2f}/hour for the cluster",
            f"YCSB table    : {self.rowsPerPart:,} rows per partition, ~{mem:.1f} GiB per server "
            f"({100 * mem / self.itype.memGiB:.0f}% of {self.itype.memGiB} GiB)",
            f"TPC-C         : {self.whPerServer} warehouses per server, ~{tpccMemGiB(self.whPerServer):.1f} GiB per server "
            f"({100 * tpccMemGiB(self.whPerServer) / self.itype.memGiB:.0f}%); PPS ~{PPS_MEM_GB} GiB",
            f"estimate      : {self.hours:.1f} h -> ${self.hours * self.costPerHour:.2f} "
            f"(5 h ${5 * self.costPerHour:.2f}, 10 h ${10 * self.costPerHour:.2f})",
        ]
        return "\n".join(lines + [f"note          : {n}" for n in self.notes])


def makePlan(itypeName: str, size: int, hours: float, rowsPerPart: Optional[int],
             price: Optional[float], livePrice: Optional[float] = None, whPerServer: Optional[int] = None) -> Plan:
    if itypeName not in INSTANCE_TYPES:
        raise RuntimeError(f"unknown --instance-type {itypeName}; known: {' '.join(INSTANCE_TYPES)} "
                           "(add it to INSTANCE_TYPES in build/prod/ProdConfig.py)")
    if not 1 <= size <= MAX_SERVERS:
        raise RuntimeError(f"--size must be 1..{MAX_SERVERS} (servers; clients match)")
    it = INSTANCE_TYPES[itypeName]
    rows = rowsPerPart or defaultRowsPerPart(it)
    wh = whPerServer or defaultWhPerServer(it)
    notes = []
    if livePrice is not None:
        usd = livePrice
        notes.append("price confirmed with the AWS Pricing API just now")
    elif price is not None:
        usd = price
        notes.append("price from --price")
    else:
        usd = it.usdPerHour
        notes.append("price is a built-in estimate, NOT confirmed: run `plan --live` or pass --price")
    if serverMemGiB(rows) > 0.85 * it.memGiB:
        notes.append(f"WARNING: the table likely does not fit; lower --rows-per-part (default for this type is "
                     f"{defaultRowsPerPart(it):,})")
    if rows < (1 << 24):
        bigger = " (m6i.2xlarge, 32 GiB, fits 8,388,608; r6i.2xlarge, 64 GiB, fits the paper's size)" \
            if it.memGiB < 32 else " (r6i.2xlarge, 64 GiB, fits the paper's size)" if it.memGiB < 64 else ""
        notes.append(f"paper used 16,777,216 rows per partition; {rows:,} makes theta>0 hot keys hotter{bigger}")
    if tpccMemGiB(wh) > 0.85 * it.memGiB:
        notes.append(f"WARNING: {wh} TPC-C warehouses per server likely do not fit; lower --wh-per-server")
    if wh != PAPER_WH_PER_SERVER:
        notes.append(f"TPC-C uses {wh} warehouses per server (paper {PAPER_WH_PER_SERVER}; needs ~"
                     f"{tpccMemGiB(PAPER_WH_PER_SERVER):.0f} GiB, e.g. m6i.2xlarge)")
    return Plan(it, size, usd, hours, rows, wh, notes)


def withNodes(cfg: BuildConfig, nodeCnt: int) -> BuildConfig:
    return replace(cfg, nodeCnt=nodeCnt)
