import subprocess
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional

from .Results import TrialResult
from .Shell import ShellTools


# Node: A single node on Deneva
@dataclass(frozen=True)
class Node:
    name: str
    ip: str
    nodeId: int
    cpus: str = ""

    def isServer(self, serverCnt: int) -> bool:
        return self.nodeId < serverCnt

    def binary(self, serverCnt: int) -> str:
        return "rundb" if self.isServer(serverCnt) else "runcl"


# Cluster: The cluster where Deneva runs
class Cluster(ABC):
    def __init__(self, nodes: List[Node], serverCnt: int, localResults: Path,
                 remoteResults: str, remoteBin: str, remoteWorkDir: str):
        self.nodes = nodes
        self.serverCnt = serverCnt
        self.localResults = localResults      # where trial logs end up on this machine
        self.remoteResults = remoteResults    # the same directory as seen by the nodes
        self.remoteBin = remoteBin            # <remoteBin>/<ALG>/{rundb,runcl}
        self.remoteWorkDir = remoteWorkDir

    @abstractmethod
    def up(self): ...

    @abstractmethod
    def down(self): ...

    @abstractmethod
    def status(self) -> str: ...

    @abstractmethod
    def startOnNode(self, node: Node, shellCmd: str) -> subprocess.Popen:
        """Start shellCmd (a /bin/bash -c string) on node; return a handle that completes when it exits."""

    def killDeneva(self, node: Node):
        self.startOnNode(node, f"pkill -f {self.remoteBin}/ || true").wait()

    def collectTrial(self, outRel: str):
        """Hook: copy a trial's logs to localResults (no-op when results are on a shared mount)."""

    @property
    def serverIds(self) -> List[int]:
        return [n.nodeId for n in self.nodes if n.isServer(self.serverCnt)]

    # runTrial: start every node's process with the same runtime args, wait, then parse the server logs.
    # Note:
    #   - delay uses Deneva's built in network delay
    def runTrial(self, alg: str, delayMs: str, outName: str, extraArgs: List[str],
                 timeoutS: int = 600) -> Optional[TrialResult]:

        outRel = f"{outName}/{alg}_d{delayMs}"
        (self.localResults / outRel).mkdir(parents=True, exist_ok=True)
        delayNs = int(round(float(delayMs) * 1_000_000))
        procs = []

        for node in self.nodes:
            self.killDeneva(node)
            cmd = (f"mkdir -p {self.remoteResults}/{outRel} && cd {self.remoteWorkDir} && timeout {timeoutS} "
                   f"{self.remoteBin}/{alg}/{node.binary(self.serverCnt)} -nid{node.nodeId} -ndly{delayNs} "
                   f"{' '.join(extraArgs)} > {self.remoteResults}/{outRel}/{node.nodeId}.out 2>&1")
            procs.append(self.startOnNode(node, cmd))

        for p in procs:
            p.wait()

        self.collectTrial(outRel)
        result = TrialResult.fromLogs(self.localResults / outRel, alg, delayMs, self.serverIds,
                                      [n.nodeId for n in self.nodes if not n.isServer(self.serverCnt)])
        if result is None:
            ShellTools.log(f"{alg} {delayMs} FAILED see {self.localResults / outRel}")

        return result
