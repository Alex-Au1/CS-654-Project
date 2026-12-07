#ifndef ROW_SUNDIAL_H
#define ROW_SUNDIAL_H

#include "global.h"

class TxnManager;
class row_t;

#define SUNDIAL_MAX_WAITS 4     // Sundial config.h MAX_NUM_WAITS

class Row_sundial {
public:
    void init(row_t * row);

    // Execution phase. RD: copy data + (wts, rts). WR: wait-die lock, then copy. Returns RCOK, WAIT or Abort.
    // (wts, rts) are handed back through txn->sd_wts / txn->sd_rts.
    RC access(access_t type, TxnManager * txn, row_t * local);
    // A waiting writer was granted the lock: copy data + (wts, rts) now.
    void post_wait(TxnManager * txn, row_t * local);

    // Validation: extend the lease of the version (wts) the txn read up to commit_ts. False = abort.
    bool try_renew(TxnManager * txn, uint64_t wts, uint64_t commit_ts);

    // Commit of a write: install the new version at commit_ts, then hand the lock to the next waiter.
    void commit_write(TxnManager * txn, row_t * data, uint64_t commit_ts);
    // Abort of a write (or a writer that never got the lock): release / leave the wait set.
    void release(TxnManager * txn);

    uint64_t get_wts() { return _wts; }

private:
    void grant_next(TxnManager * releaser);   // latch held

    pthread_mutex_t * latch;
    row_t * _row;
    volatile uint64_t _wts;     // last write timestamp
    volatile uint64_t _rts;     // end of the lease
    TxnManager * _owner;        // write-lock owner, NULL = unlocked
    TxnManager * _waiters[SUNDIAL_MAX_WAITS];   // sorted by timestamp, ascending (oldest first)
    uint32_t _num_waiters;
};

#endif
