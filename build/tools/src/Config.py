from dataclasses import dataclass
from enum import Enum
from typing import Dict, List, Tuple


# CcAlg: Enum for the different concurrency control algorithms to be supported by Deneva
class CcAlg(Enum):
    NoWait = "NO_WAIT"
    WaitDie = "WAIT_DIE"
    Timestamp = "TIMESTAMP"
    Mvcc = "MVCC"
    Maat = "MAAT"
    Calvin = "CALVIN"
    Sundial = "SUNDIAL"     # not in the Deneva paper: our port (concurrency_control/sundial.*, row_sundial.*)
    Aria = "ARIA"           # not in the Deneva paper: our port (concurrency_control/aria.*, row_aria.*)
    Bamboo = "BAMBOO"       # not in the Deneva paper: our port (concurrency_control/bamboo.*, row_bamboo.*)
    WoundWait = "WOUND_WAIT"  # baseline for BAMBOO: the same machinery without retiring (row_ww.*)


# ALL_ALGS: the paper's six protocols, the default for builds and sweeps. KNOWN_ALGS: everything --algs accepts.
ALL_ALGS: List[str] = [alg.value for alg in CcAlg if alg not in (CcAlg.Sundial, CcAlg.Aria, CcAlg.Bamboo,
                                                                             CcAlg.WoundWait)]
KNOWN_ALGS: List[str] = [alg.value for alg in CcAlg]


# ConfigTools: which protocol runs on which workload. Ports that hook only some benchmarks are listed in
# ALG_WORKLOADS (BAMBOO / WOUND_WAIT: abort checks only in benchmarks/ycsb_txn.cpp); every other protocol runs all.
class ConfigTools:
    ALG_WORKLOADS: Dict[str, List[str]] = {CcAlg.Bamboo.value: ["ycsb"], CcAlg.WoundWait.value: ["ycsb"]}

    @staticmethod
    def supports(alg: str, workload: str) -> bool:
        return workload.lower() in ConfigTools.ALG_WORKLOADS.get(alg, [workload.lower()])

    # split: (protocols that run on workload, protocols that do not), each in the given order
    @staticmethod
    def split(algs: List[str], workload: str) -> Tuple[List[str], List[str]]:
        return ([a for a in algs if ConfigTools.supports(a, workload)],
                [a for a in algs if not ConfigTools.supports(a, workload)])


# BuildConfig: compile-time config.h settings for one experiment build.
# Defaults follow the paper's Fig 9 setup
@dataclass
class BuildConfig:
    nodeCnt: int = 2
    threadCnt: int = 2
    clientThreadCnt: int = 2
    clientRemThreadCnt: int = 1
    clientSendThreadCnt: int = 1
    coreCnt: int = 2
    rowsPerPart: int = 2097152
    zipfTheta: float = 0.6
    txnWritePerc: float = 0.5
    tupWritePerc: float = 0.5
    maxTxnInFlight: int = 10000
    warmupS: int = 30
    doneS: int = 30
    setAffinity: bool = False      # docker --cpuset-cpus does the pinning locally
    environmentEc2: bool = False   # False: bind to ifconfig.txt addresses instead of eth0
    networkDelayTest: bool = True  # built-in server->server delay (-ndly<ns>); False builds the paper's plain path
    workload: str = "YCSB"         # YCSB, TPCC or PPS

    # Serializability checks
    sundialVerify: bool = False
    ariaVerify: bool = False
    bambooVerify: bool = False

    def defines(self, alg: str) -> Dict[str, str]:
        def b(v: bool) -> str:
            return "true" if v else "false"
        extra = {"SUNDIAL_VERIFY": b(self.sundialVerify)} if alg == CcAlg.Sundial.value else {}
        if alg == CcAlg.Aria.value:
            extra = {"ARIA_VERIFY": b(self.ariaVerify)}
        if alg in (CcAlg.Bamboo.value, CcAlg.WoundWait.value):
            extra = {"BB_VERIFY": b(self.bambooVerify)}
        return extra | {
            "NODE_CNT": str(self.nodeCnt),
            "THREAD_CNT": str(self.threadCnt),
            "CLIENT_THREAD_CNT": str(self.clientThreadCnt),
            "CLIENT_REM_THREAD_CNT": str(self.clientRemThreadCnt),
            "CLIENT_SEND_THREAD_CNT": str(self.clientSendThreadCnt),
            "CORE_CNT": str(self.coreCnt),
            "CC_ALG": alg,
            "WORKLOAD": self.workload,
            "SYNTH_TABLE_SIZE": str(self.rowsPerPart * self.nodeCnt),
            "ZIPF_THETA": str(self.zipfTheta),
            "TXN_WRITE_PERC": str(self.txnWritePerc),
            "TUP_WRITE_PERC": str(self.tupWritePerc),
            "MAX_TXN_IN_FLIGHT": str(self.maxTxnInFlight),
            "INIT_PARALLELISM": str(self.coreCnt),
            "TPORT_TYPE": "TCP",
            "SET_AFFINITY": b(self.setAffinity),
            "ENVIRONMENT_EC2": b(self.environmentEc2),
            "NETWORK_DELAY_TEST": b(self.networkDelayTest),   # built-in server->server delay, set with -ndly<ns>
            "NETWORK_DELAY": "0UL",
            "WARMUP_TIMER": f"{self.warmupS} * BILLION",
            "DONE_TIMER": f"{self.doneS} * BILLION",
        }
