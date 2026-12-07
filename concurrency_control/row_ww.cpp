#include "global.h"
#include "row_ww.h"

#if CC_ALG == WOUND_WAIT

#include "row.h"
#include "txn.h"

static inline bool older(ts_t a, ts_t b) { return a < b; }

static inline bool conflict(lock_t a, lock_t b) {
    if (a == LOCK_NONE || b == LOCK_NONE) return false;
    return a == LOCK_EX || b == LOCK_EX;
}

static inline void l_put_tail(BBLockEntry *& h, BBLockEntry *& t, BBLockEntry * e) {
    e->next = NULL;
    e->prev = t;
    if (t) t->next = e; else h = e;
    t = e;
}

static inline void l_insert_before(BBLockEntry *& h, BBLockEntry * pos, BBLockEntry * e) {
    e->next = pos;
    e->prev = pos->prev;
    if (pos->prev) pos->prev->next = e; else h = e;
    pos->prev = e;
}

static inline void l_remove(BBLockEntry *& h, BBLockEntry *& t, BBLockEntry * e) {
    if (e->prev) e->prev->next = e->next; else h = e->next;
    if (e->next) e->next->prev = e->prev; else t = e->prev;
    e->next = NULL;
    e->prev = NULL;
}

void Row_ww::init(row_t * row) {
    _row = row;
    owners = owners_tail = NULL;
    waiters_head = waiters_tail = NULL;
    owner_cnt = 0;
    waiter_cnt = 0;
    lock_type = LOCK_NONE;
    ver = 0;
    pthread_spin_init(&latch, PTHREAD_PROCESS_PRIVATE);
}

void Row_ww::grant(BBLockEntry * e) {
    l_put_tail(owners, owners_tail, e);
    owner_cnt++;
    lock_type = e->type;
    e->status = BBL_OWNER;
    e->data->copy(_row);
    e->ver_before = ver;
    e->ver_read = ver;
}

RC Row_ww::lock_get(lock_t type, TxnManager * txn, BBLockEntry * e) {
    RC rc;
    e->type = type;
    e->status = BBL_DROPPED;
    e->next = e->prev = NULL;
    lock();
    if (owner_cnt == 0 && !waiters_head) {
        grant(e);
        rc = RCOK;
    } else {
        ts_t ts = txn->get_timestamp();
        // wound younger conflicting owners
        BBLockEntry * en = owners;
        while (en) {
            BBLockEntry * nx = en->next;
            if (older(ts, en->txn->get_timestamp()) && conflict(en->type, type)) {
                if (bb_man.wound(en->txn, txn, false) == BB_ABORTED) {
                    l_remove(owners, owners_tail, en);
                    en->status = BBL_DROPPED;
                    owner_cnt--;
                    if (owner_cnt == 0)
                        lock_type = LOCK_NONE;
                }
            }
            en = nx;
        }
        // queue in timestamp order
        en = waiters_head;
        while (en && !older(ts, en->txn->get_timestamp()))
            en = en->next;
        if (en)
            l_insert_before(waiters_head, en, e);
        else
            l_put_tail(waiters_head, waiters_tail, e);
        e->status = BBL_WAITER;
        waiter_cnt++;
        rc = bring_next(txn, txn) ? RCOK : WAIT;
    }
    if (rc == WAIT) {
        txn->bb_wait_entry = e;
        bb_man.park(txn, BBW_LOCK);
    }
    unlock();
    return rc;
}

bool Row_ww::bring_next(TxnManager * requester, TxnManager * by) {
    bool has = false;
    while (waiters_head && (owner_cnt == 0 || !conflict(lock_type, waiters_head->type))) {
        BBLockEntry * en = waiters_head;
        l_remove(waiters_head, waiters_tail, en);
        waiter_cnt--;
        grant(en);
        if (en->txn == requester)
            has = true;
        else
            bb_man.wake(en->txn, by ? by->get_thd_id() : 0);
    }
    return has;
}

void Row_ww::lock_release(BBLockEntry * e, RC rc) {
    lock();
    if (e->status == BBL_OWNER) {
        l_remove(owners, owners_tail, e);
        owner_cnt--;
        if (owner_cnt == 0)
            lock_type = LOCK_NONE;
        if (rc != Abort && e->type == LOCK_EX) {
            _row->copy(e->data);
            ver = e->stamp;
        }
    } else if (e->status == BBL_WAITER) {
        l_remove(waiters_head, waiters_tail, e);
        waiter_cnt--;
    }
    e->status = BBL_DROPPED;
    bring_next(NULL, e->txn);
    unlock();
}

static void ww_dump_list(FILE * f, uint64_t key, const char * name, BBLockEntry * en) {
    for (; en; en = en->next)
        fprintf(f, "E %lu %s %lu %lu %s 1\n", key, name, en->txn->get_txn_id(), en->txn->get_timestamp(),
                en->type == LOCK_EX ? "W" : "R");
}

void Row_ww::dump(FILE * f) {
    uint64_t key = _row->get_primary_key();
    fprintf(f, "R %lu\n", key);
    ww_dump_list(f, key, "own", owners);
    ww_dump_list(f, key, "wait", waiters_head);
}

#endif
