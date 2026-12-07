#ifndef ROW_BAMBOO_H
#define ROW_BAMBOO_H

#include "global.h"
#include "bamboo.h"

#if CC_ALG == BAMBOO

class row_t;
class TxnManager;

class Row_bamboo {
public:
    void init(row_t * row);
    // RCOK: granted (e->data holds what to read / write); WAIT: queued and the txn is parked; Abort.
    RC lock_get(lock_t type, TxnManager * txn, BBLockEntry * e);
    void lock_release(BBLockEntry * e, RC rc);
    RC lock_retire(BBLockEntry * e);
    void dump(FILE * f);   // BB_DEBUG_DUMP
    uint64_t ver;   // stamp of the write whose data is in the tuple (0 = loaded value)
private:
    pthread_spinlock_t latch;
    row_t * _row;
    BBLockEntry * owners;
    BBLockEntry * retired_head;
    BBLockEntry * retired_tail;
    BBLockEntry * waiters_head;
    BBLockEntry * waiters_tail;
    uint32_t retired_cnt;
    uint32_t waiter_cnt;

    void lock() { pthread_spin_lock(&latch); }
    void unlock() { pthread_spin_unlock(&latch); }
    void grant_copy(BBLockEntry * e);
    void update_retire_info(BBLockEntry * en, BBLockEntry * prev);
    void dec_barrier(BBLockEntry * en, TxnManager * by);
    RC insert_read(BBLockEntry * e, ts_t ts);
    void wound_retired(ts_t ts, BBLockEntry * e);
    void wound_owner(BBLockEntry * e);
    void add_to_waiters(BBLockEntry * e);
    bool bring_next(TxnManager * requester, TxnManager * by);
    BBLockEntry * rm_from_retired(BBLockEntry * en, bool is_abort, TxnManager * by);
    void update_entry(BBLockEntry * en, TxnManager * by);
    BBLockEntry * remove_descendants(BBLockEntry * en, TxnManager * by);
};

#endif
#endif
