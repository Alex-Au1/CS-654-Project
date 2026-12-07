#ifndef _SUNDIAL_H_
#define _SUNDIAL_H_

#include "global.h"

class TxnManager;
class Access;

#ifndef SUNDIAL_VERIFY
#define SUNDIAL_VERIFY false
#endif
#define SUNDIAL_VERIFY_DIR "/deneva/results/sundial_verify"

// Counters printed in the [sundial] summary line (measured window only). Names follow Sundial's stats.
enum SundialStat {
    SD_RENEWALS = 0,        // num_renewals: read leases that had to be extended
    SD_NO_RENEW,            // num_no_need_to_renewal
    SD_ABORT_RS1,           // int_aborts_rs1: version changed
    SD_ABORT_RS2,           // int_aborts_rs2: new version's wts == commit_ts + 1
    SD_ABORT_RS3,           // int_aborts_rs3: tuple locked by another writer
    SD_ABORT_WS,            // write-lock conflict, wait-die says die (or wait set full)
    SD_ABORT_URGENT,        // int_urgentwrite: commit_ts <= rts of a locked write (must stay 0)
    SD_LOCK_WAIT,           // writer queued behind a younger owner
    SD_CTS_LOWER,           // a participant's own minimum exceeded the commit_ts it got (must stay 0)
    SD_NUM_STATS
};

#define SD_MAX_THREADS 256

class Sundial {
public:
    void init();
    // Coordinator's starting minimum commit ts (Sundial: thread's max committed ts - 10).
    uint64_t start_cts(uint64_t thd_id);
    // After a successful get_row: copy (wts, rts) to the access and fold them into the minimum commit ts.
    void on_access(TxnManager * txn, Access * access);
    // Prepare / local validation: renew read leases up to txn->commit_timestamp.
    RC validate(TxnManager * txn);
    // A participant got the final commit_ts (RPREPARE or RFIN).
    void set_commit_ts(TxnManager * txn, uint64_t commit_ts);
    // Before the accesses are released on commit.
    void on_commit(TxnManager * txn);

    void count(TxnManager * txn, SundialStat s);
    void print();
#if SUNDIAL_VERIFY
    void dump_verify_log();
#endif

private:
    struct alignas(64) PerThread {
        uint64_t max_cts;
        uint64_t stats[SD_NUM_STATS];
    };
    PerThread _thd[SD_MAX_THREADS];
};

extern Sundial sundial_man;

#endif
