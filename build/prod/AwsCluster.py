"""SSH-driven Deneva cluster on EC2 instances (subclass of tools.src.Cluster.Cluster).

A *view* is the n-server / n-client slice of the launched instances that one Deneva build (NODE_CNT=n) runs on:
servers[off:off+n] get node ids 0..n-1 and clients[off:off+n] get n..2n-1. Each view has its own working
directory on its nodes (v<n>o<off>/ with ifconfig.txt of private IPs and benchmarks/YCSB_schema.txt; Deneva finds
both relative to its cwd), so disjoint views can run at the same time.
"""
import shlex
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from tools.src.Cluster import Cluster, Node
from tools.src.Shell import ShellTools
from Ec2 import Host, Inventory
from ProdConfig import REMOTE_ROOT, SSH_USER


# Ssh: one place for ssh/scp options. ControlMaster keeps one connection per host, so the many short commands of a
# sweep (kill, start, fetch) do not each pay a TCP + key exchange round trip over the internet.
class Ssh:
    def __init__(self, keyFile: Path, knownHosts: Path, controlDir: Path):
        self.keyFile = keyFile
        self.knownHosts = knownHosts
        self.controlDir = controlDir

    def opts(self) -> List[str]:
        self.controlDir.mkdir(parents=True, exist_ok=True)
        return ["-i", str(self.keyFile), "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new",
                "-o", f"UserKnownHostsFile={self.knownHosts}", "-o", "ConnectTimeout=10",
                "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=6",
                "-o", "ControlMaster=auto", "-o", f"ControlPath={self.controlDir}/%C", "-o", "ControlPersist=15m",
                "-o", "LogLevel=ERROR"]

    def cmd(self, ip: str, shellCmd: str) -> List[str]:
        return ["ssh", *self.opts(), f"{SSH_USER}@{ip}", "bash -c " + shlex.quote(shellCmd)]

    def popen(self, ip: str, shellCmd: str, **kw) -> subprocess.Popen:
        return subprocess.Popen(self.cmd(ip, shellCmd), stdin=subprocess.DEVNULL, **kw)

    def run(self, ip: str, shellCmd: str, input: Optional[bytes] = None, check: bool = True,
            timeout: float = 300) -> subprocess.CompletedProcess:
        p = subprocess.run(self.cmd(ip, shellCmd), input=input, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           timeout=timeout, stdin=None if input is not None else subprocess.DEVNULL)
        if check and p.returncode != 0:
            raise RuntimeError(f"ssh {ip} failed ({p.returncode}): {shellCmd[:120]}\n"
                               + p.stdout.decode(errors="replace")[-2000:])
        return p

    def scpFrom(self, ip: str, remote: str, localDir: Path, check: bool = False) -> int:
        localDir.mkdir(parents=True, exist_ok=True)
        p = subprocess.run(["scp", "-q", *self.opts(), f"{SSH_USER}@{ip}:{remote}", str(localDir) + "/"],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        if check and p.returncode != 0:
            raise RuntimeError(f"scp from {ip}:{remote} failed: {p.stderr.decode(errors='replace')}")
        return p.returncode

    def waitReady(self, hosts: Sequence[Host], timeoutS: float = 600):
        deadline = time.time() + timeoutS
        pending = list(hosts)
        while pending:
            with ThreadPoolExecutor(16) as pool:
                ok = list(pool.map(lambda h: self.run(h.publicIp, "cloud-init status --wait >/dev/null 2>&1; true",
                                                      check=False, timeout=400).returncode == 0, pending))
            pending = [h for h, good in zip(pending, ok) if not good]
            if pending:
                if time.time() > deadline:
                    raise RuntimeError("no SSH to " + " ".join(f"{h.name}({h.publicIp})" for h in pending))
                ShellTools.log(f"waiting for SSH on {' '.join(h.name for h in pending)} ...")
                time.sleep(10)


def parallel(fn, items, workers: int = 16) -> list:
    with ThreadPoolExecutor(min(workers, max(1, len(items)))) as pool:
        return list(pool.map(fn, items))


# AwsCluster: one view (n servers + n clients at offset off) of the launched instances
class AwsCluster(Cluster):
    def __init__(self, inv: Inventory, ssh: Ssh, localResults: Path, n: int, offset: int = 0,
                 workload: str = "ycsb"):
        if offset + n > inv.size:
            raise RuntimeError(f"view n={n} at offset {offset} needs {offset + n} servers and clients; "
                               f"the cluster has {inv.size}")
        self.inv = inv
        self.ssh = ssh
        self.n = n
        self.offset = offset
        self.workload = workload
        hosts = inv.servers[offset:offset + n] + inv.clients[offset:offset + n]
        nodes = [Node(h.name, h.privateIp, nid) for nid, h in enumerate(hosts)]
        self.publicIp: Dict[str, str] = {h.name: h.publicIp for h in hosts}
        super().__init__(nodes, serverCnt=n, localResults=localResults, remoteResults=f"{REMOTE_ROOT}/results",
                         remoteBin=f"{REMOTE_ROOT}/bin/{workload}/n{n}", remoteWorkDir=f"{REMOTE_ROOT}/v{n}o{offset}")

    @property
    def label(self) -> str:
        return f"{self.workload} n{self.n}@{self.offset}"

    def ifconfig(self) -> str:
        return "".join(f"{node.ip}\n" for node in self.nodes)   # node-id order: servers then clients

    # up: write this view's working directory on its nodes (idempotent; cheap enough to run before every sweep)
    def up(self):
        # Deneva reads benchmarks/<WL>_schema.txt relative to its cwd (YCSB, TPCC_full, PPS)
        schemas = sorted((Path(__file__).resolve().parents[2] / "benchmarks").glob("*_schema.txt"))
        wd = self.remoteWorkDir
        script = (f"set -e; mkdir -p {wd}/benchmarks {self.remoteResults}; "
                  f"printf %s {shlex.quote(self.ifconfig())} > {wd}/ifconfig.txt; "
                  + "".join(f"printf %s {shlex.quote(s.read_text())} > {wd}/benchmarks/{s.name}; " for s in schemas) +
                  f"test -d {self.remoteBin} || {{ echo 'no binaries in {self.remoteBin}: run setup'; exit 3; }}")
        parallel(lambda node: self.ssh.run(self.publicIp[node.name], script), self.nodes)
        ShellTools.log(f"view {self.label}: {' '.join(f'{nd.name}={nd.nodeId}' for nd in self.nodes)} ready")

    def down(self):
        parallel(self.killDeneva, self.nodes)

    # Emulated two-region WAN (paper Table 2). 
    def region(self, node: Node) -> int:
        return (node.nodeId % self.n) % 2

    def _netDev(self) -> str:
        """bash: the NIC that routes to $PEER (ens5 on Nitro; looked up rather than assumed)."""
        return "DEV=$(ip -o route get $PEER | awk '{for(i=1;i<NF;i++) if($i==\"dev\"){print $(i+1); exit}}'); "

    def applyWan(self, rttMs: float):
        if len({self.region(nd) for nd in self.nodes}) < 2:
            raise RuntimeError("the WAN needs nodes in both regions (n >= 2)")
        halfMs = rttMs / 2

        def setup(node: Node) -> str:
            far = [nd.ip for nd in self.nodes if self.region(nd) != self.region(node)]
            script = (f"set -e; PEER={far[0]}; " + self._netDev() +
                      "if ! sudo modprobe sch_netem 2>/dev/null; then "
                      "sudo DEBIAN_FRONTEND=noninteractive apt-get update -qq >/dev/null; "
                      "sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq linux-modules-extra-$(uname -r) "
                      ">/dev/null; sudo modprobe sch_netem; fi; "
                      "sudo tc qdisc del dev $DEV root 2>/dev/null || true; "
                      "sudo tc qdisc add dev $DEV root handle 1: prio bands 4 priomap 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0; "
                      f"sudo tc qdisc add dev $DEV parent 1:4 handle 40: netem delay {halfMs:g}ms limit 1000000; "
                      + "".join(f"sudo tc filter add dev $DEV protocol ip parent 1:0 prio 1 u32 match ip dst {ip}/32 "
                                f"flowid 1:4; " for ip in far) +
                      "echo $DEV")
            return self.ssh.run(self.publicIp[node.name], script, timeout=600).stdout.decode().strip().splitlines()[-1]
        devs = parallel(setup, self.nodes)
        ShellTools.log(f"WAN {rttMs:g} ms RTT: netem {halfMs:g} ms each way on " +
                       ", ".join(f"{nd.name}({'east' if self.region(nd) == 0 else 'west'}, {d})"
                                 for nd, d in zip(self.nodes, devs)))
        self.checkWan(rttMs)

    def pingMs(self, node: Node, ip: str) -> Optional[float]:
        out = self.ssh.run(self.publicIp[node.name], f"ping -c 5 -i 0.2 -q {ip} | awk -F/ '/^rtt|^round-trip/{{print $5}}'",
                           check=False).stdout.decode().strip()
        try:
            return float(out.splitlines()[-1])
        except (ValueError, IndexError):
            return None

    def checkWan(self, rttMs: float):
        """Every node pings one node in the other region (expect ~rttMs) and one in its own (expect < 5 ms)."""
        def probe(node: Node):
            far = next(nd for nd in self.nodes if self.region(nd) != self.region(node))
            near = next((nd for nd in self.nodes if nd is not node and self.region(nd) == self.region(node)), None)
            return node, far, self.pingMs(node, far.ip), near, (self.pingMs(node, near.ip) if near else None)
        bad = []
        for node, far, farMs, near, nearMs in parallel(probe, self.nodes):
            ShellTools.log(f"  ping {node.name}->{far.name} {farMs} ms (other region)"
                           + (f", {node.name}->{near.name} {nearMs} ms (same region)" if near else ""))
            if farMs is None or not 0.9 * rttMs <= farMs <= 1.15 * rttMs + 3:
                bad.append(f"{node.name}->{far.name} {farMs} ms")
            if near and (nearMs is None or nearMs > 5):
                bad.append(f"{node.name}->{near.name} {nearMs} ms")
        if bad:
            raise RuntimeError(f"WAN emulation check failed (want ~{rttMs:g} ms across regions, < 5 ms within): "
                               + "; ".join(bad))

    def clearWan(self):
        peer = self.nodes[1].ip
        parallel(lambda nd: self.ssh.run(self.publicIp[nd.name], f"PEER={peer if nd is not self.nodes[1] else self.nodes[0].ip}; "
                                         + self._netDev() + "sudo tc qdisc del dev $DEV root 2>/dev/null; true",
                                         check=False), self.nodes)
        ShellTools.log("WAN emulation removed")

    def status(self) -> str:
        cmd = "echo $(hostname) up $(cut -d' ' -f1 /proc/uptime)s load $(cut -d' ' -f1-3 /proc/loadavg) " \
              "mem_avail_MB $(awk '/MemAvailable/{print int($2/1024)}' /proc/meminfo) deneva $(pgrep -fc '[/]" + REMOTE_ROOT[1:] + "/bin/')"
        outs = parallel(lambda nd: self.ssh.run(self.publicIp[nd.name], cmd, check=False).stdout.decode().strip(),
                        self.nodes)
        return "\n".join(f"{nd.name:4s} id{nd.nodeId:<3d} {nd.ip:15s} {o}" for nd, o in zip(self.nodes, outs))

    def startOnNode(self, node: Node, shellCmd: str) -> subprocess.Popen:
        # nanomsg opens a few sockets per peer and send thread; raise the fd limit for 16-node runs
        return self.ssh.popen(self.publicIp[node.name], "ulimit -n 65536 2>/dev/null; " + shellCmd,
                              stdout=subprocess.DEVNULL)

    def killDeneva(self, node: Node):
        # "[/]home..." matches the binaries but not this bash -c command line itself
        self.ssh.run(self.publicIp[node.name], f"pkill -KILL -f '[/]{REMOTE_ROOT[1:]}/bin/' ; sleep 0.2; true",
                     check=False)

    def collectTrial(self, outRel: str):
        local = self.localResults / outRel
        parallel(lambda nd: self.ssh.scpFrom(self.publicIp[nd.name], f"{self.remoteResults}/{outRel}/{nd.nodeId}.out",
                                             local), self.nodes)


# deployBinaries: ship the stripped, xz-compressed builds (servers get rundb, clients get runcl) to every instance
def deployBinaries(inv: Inventory, ssh: Ssh, bundles: Dict[str, Path]):
    def push(h: Host):
        data = bundles[h.role].read_bytes()
        ssh.run(h.publicIp, f"set -e; mkdir -p {REMOTE_ROOT}/bin && tar -xJf - -C {REMOTE_ROOT}/bin && "
                            f"ls {REMOTE_ROOT}/bin | tr '\\n' ' '", input=data, timeout=900)
        return h.name
    ShellTools.log(f"uploading {', '.join(f'{r}: {p.stat().st_size / 1e6:.1f} MB' for r, p in bundles.items())} "
        f"to {len(inv.hosts())} instances ...")
    done = parallel(push, inv.hosts(), workers=8)
    ShellTools.log(f"binaries on {' '.join(done)}")


def clockReport(inv: Inventory, ssh: Ssh) -> str:
    cmd = ("chronyc -n sources 2>/dev/null | grep '^\\^\\*' | awk '{print \"src\", $2}'; "
           "chronyc tracking 2>/dev/null | awk -F': ' '/System time|Leap status/{print $2}' | paste -sd ' '")
    outs = parallel(lambda h: ssh.run(h.publicIp, cmd, check=False).stdout.decode().replace("\n", " ").strip(),
                    inv.hosts())
    return "\n".join(f"{h.name:4s} {o}" for h, o in zip(inv.hosts(), outs))
