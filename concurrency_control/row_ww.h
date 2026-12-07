#ifndef ROW_WW_H
#define ROW_WW_H

#include "global.h"
#include "bamboo.h"

#if CC_ALG == WOUND_WAIT

class row_t;
class TxnManager;

class Row_ww {
public:
    void init(row_t * row);
    RC lock_get(lock_t type, TxnManager * txn, BBLockEntry * e);
    void dump(FILE * f);   // BB_DEBUG_DUMP
    void lock_release(BBLockEntry * e, RC rc);
    uint64_t ver;
private:
    pthread_spinlock_t latch;
    row_t * _row;
    BBLockEntry * owners;        // doubly linked; all LOCK_SH or one LOCK_EX
    BBLockEntry * owners_tail;
    BBLockEntry * waiters_head;
    BBLockEntry * waiters_tail;
    uint32_t owner_cnt;
    uint32_t waiter_cnt;
    lock_t lock_type;

    void lock() { pthread_spin_lock(&latch); }
    void unlock() { pthread_spin_unlock(&latch); }
    void grant(BBLockEntry * e);
    bool bring_next(TxnManager * requester, TxnManager * by);
};

#endif
#endif
