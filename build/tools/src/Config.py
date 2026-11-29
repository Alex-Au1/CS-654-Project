from dataclasses import dataclass
from enum import Enum
from typing import Dict, List


# CcAlg: Enum for the different concurrency control algorithms to be supported by Deneva
class CcAlg(Enum):
    NoWait = "NO_WAIT"
    WaitDie = "WAIT_DIE"
    Timestamp = "TIMESTAMP"
    Mvcc = "MVCC"
    Maat = "MAAT"
    Calvin = "CALVIN"


ALL_ALGS: List[str] = [alg.value for alg in CcAlg]


# BuildConfig: compile-time config.h settings for one experiment build.
# Defaults follow the paper's Fig 9 setup (YCSB, theta=0.6, 50% update txns, 10k txns in flight per server),
# scaled for 2-core nodes. Paper values: THREAD_CNT=4, 16.7M rows per partition, 60 s warm-up + 60 s measured.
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
    workload: str = "YCSB"         # YCSB, TPCC or PPS (compile-time in Deneva)

    def defines(self, alg: str) -> Dict[str, str]:
        def b(v: bool) -> str:
            return "true" if v else "false"
        return {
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
