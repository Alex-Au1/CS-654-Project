/*
   Bamboo per-tuple lock list (see row_bamboo.h). Port of Bamboo-Public/concurrency_control/row_bamboo.cpp.
*/
#include "global.h"
#include "row_bamboo.h"

#if CC_ALG == BAMBOO

#include "row.h"
#include "txn.h"

// a has a higher priority (is older) than b
static inline bool older(ts_t a, ts_t b) { return a < b; }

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

void Row_bamboo::init(row_t * row) {
    _row = row;
    owners = NULL;
    retired_head = retired_tail = NULL;
    waiters_head = waiters_tail = NULL;
    retired_cnt = 0;
    waiter_cnt = 0;
    ver = 0;
    pthread_spin_init(&latch, PTHREAD_PROCESS_PRIVATE);
}

// Called under the latch when a request is granted: what the txn sees is fixed now.
void Row_bamboo::grant_copy(BBLockEntry * e) {
    e->data->copy(_row);
    if (e->type == LOCK_EX)
        e->orig_data->copy(_row);
    e->ver_before = ver;
    e->ver_read = ver;
}

// UPDATE_RETIRE_INFO: `en` (own entry) joins right after `prev`.
void Row_bamboo::update_retire_info(BBLockEntry * en, BBLockEntry * prev) {
    if (prev) {
        if (en->type == LOCK_EX) {
            en->is_cohead = false;
            bb_man.inc_self(en->txn);
        } else if (prev->type == LOCK_SH) {
            en->is_cohead = prev->is_cohead;
            if (!en->is_cohead)
                bb_man.inc_self(en->txn);
        } else {
            en->is_cohead = false;
            bb_man.inc_self(en->txn);
        }
    } else {
        en->is_cohead = true;
    }
}

void Row_bamboo::dec_barrier(BBLockEntry * en, TxnManager * by) {
    if (en->is_cohead) {
        bb_man.count(by, BB_S_INV_BARRIER);
        return;
    }
    en->is_cohead = true;
    bb_man.dec(en->txn, by);
}

RC Row_bamboo::lock_get(lock_t type, TxnManager * txn, BBLockEntry * e) {
    RC rc;
    e->type = type;
    e->status = BBL_DROPPED;
    e->is_cohead = false;
    e->next = e->prev = NULL;
    lock();
    ts_t ts = txn->get_timestamp();
    if (type == LOCK_SH) {
        if (owners && older(owners->txn->get_timestamp(), ts)) {
            add_to_waiters(e);          // an older writer owns it: wait
            rc = WAIT;
        } else if (!owners && waiters_head && older(waiters_head->txn->get_timestamp(), ts)) {
            add_to_waiters(e);
            rc = WAIT;
        } else {
            rc = insert_read(e, ts);
        }
    } else {
        if (!retired_head && !owners && !waiters_head) {
            owners = e;
            e->status = BBL_OWNER;
            update_retire_info(e, NULL);
            grant_copy(e);
            rc = RCOK;
        } else {
            wound_retired(ts, e);
            if (owners && older(ts, owners->txn->get_timestamp()))
                wound_owner(e);
            add_to_waiters(e);
            rc = bring_next(txn, txn) ? RCOK : WAIT;
        }
    }
    if (rc == WAIT) {
        txn->bb_wait_entry = e;
        bb_man.park(txn, BBW_LOCK);
    }
    unlock();
    return rc;
}

// Reads always retire at once (BB_ALWAYS_RETIRE_READ). BB_OPT_RAW: an older reader slots in before the first
// younger RUNNING writer and reads that writer's pre-image instead of wounding it. A prepared / committed writer
// is treated as committed (the reader goes after it) and, being younger, is asked to abort (C4).
RC Row_bamboo::insert_read(BBLockEntry * e, ts_t ts) {
    TxnManager * txn = e->txn;
    BBLockEntry * en = retired_head;
    while (en) {
        if (en->type == LOCK_EX && older(ts, en->txn->get_timestamp())) {
            if (bb_man.inc_if_running(en->txn)) {
                if (en->is_cohead)
                    en->is_cohead = false;   // keep the increment: it now waits for the reader
                else
                    bb_man.undo_inc(en->txn);
                break;
            }
            if (bb_man.is_aborted(en->txn)) {
                // A younger writer that is already aborted (wounded elsewhere) must not make an older reader wait
                // or depend on it: its txn may release only much later (its home waits for a remote part), and
                // waiting for a younger txn breaks wound-wait's deadlock freedom. Roll it back now, as a writer
                // would (wound_retired): everything after it read its data and is cascaded.
                en = rm_from_retired(en, true, txn);
                continue;
            }
            bb_man.request_wound(en->txn, txn);
        }
        en = en->next;
    }
    if (en) {
        update_retire_info(e, en->prev);
        l_insert_before(retired_head, en, e);
        retired_cnt++;
        e->status = BBL_RETIRED;
        e->data->copy(en->orig_data);
        e->ver_read = en->ver_before;
        e->ver_before = en->ver_before;
        bb_man.count(txn, BB_S_RAW_READS);
        return RCOK;
    }
    if (owners) {
        // the owner is younger than the reader (else lock_get made it wait)
        if (bb_man.inc_if_running(owners->txn)) {
            if (owners->is_cohead)
                owners->is_cohead = false;
            else
                bb_man.undo_inc(owners->txn);
            update_retire_info(e, retired_tail);
            l_put_tail(retired_head, retired_tail, e);
            retired_cnt++;
            e->status = BBL_RETIRED;
            e->data->copy(owners->orig_data);
            e->ver_read = owners->ver_before;
            e->ver_before = owners->ver_before;
            bb_man.count(txn, BB_S_RAW_READS);
            return RCOK;
        }
        if (bb_man.is_aborted(owners->txn)) {
            // aborted younger owner (see above): drop it like wound_owner; it has not retired, so the tuple
            // still holds its pre-image
            owners->status = BBL_DROPPED;
            owners->next = owners->prev = NULL;
            owners = NULL;
        } else {
            bb_man.request_wound(owners->txn, txn);   // prepared / committed: wait for its decision (C4)
            add_to_waiters(e);
            return WAIT;
        }
    }
    if (waiters_head) {
        // the owner was dropped above: waiters that queued behind it go first in timestamp order, with this read
        add_to_waiters(e);
        return bring_next(txn, txn) ? RCOK : WAIT;
    }
    update_retire_info(e, retired_tail);
    l_put_tail(retired_head, retired_tail, e);
    retired_cnt++;
    e->status = BBL_RETIRED;
    grant_copy(e);
    return RCOK;
}

// A writer wounds every younger retired entry (and with it, by cascade, everything after a wounded writer).
void Row_bamboo::wound_retired(ts_t ts, BBLockEntry * e) {
    BBLockEntry * en = retired_head;
    while (en) {
        if (older(ts, en->txn->get_timestamp())) {
            if (bb_man.wound(en->txn, e->txn, false) == BB_ABORTED) {
                en = rm_from_retired(en, true, e->txn);
                continue;
            }
            bb_man.request_wound(en->txn, e->txn);
        }
        en = en->next;
    }
}

void Row_bamboo::wound_owner(BBLockEntry * e) {
    if (bb_man.wound(owners->txn, e->txn, false) == BB_ABORTED) {
        // the owner has not retired, so the tuple still holds its pre-image: nothing to roll back
        owners->status = BBL_DROPPED;
        owners->next = owners->prev = NULL;
        owners = NULL;
    } else {
        bb_man.request_wound(owners->txn, e->txn);
    }
}

void Row_bamboo::add_to_waiters(BBLockEntry * e) {
    ts_t ts = e->txn->get_timestamp();
    BBLockEntry * en = waiters_head;
    while (en && !older(ts, en->txn->get_timestamp()))
        en = en->next;
    if (en)
        l_insert_before(waiters_head, en, e);
    else
        l_put_tail(waiters_head, waiters_tail, e);
    e->status = BBL_WAITER;
    waiter_cnt++;
}

// Promote waiters while there is no owner. Returns true if `requester` itself was promoted.
bool Row_bamboo::bring_next(TxnManager * requester, TxnManager * by) {
    bool has = false;
    BBLockEntry * en = waiters_head;
    while (en && !owners) {
        BBLockEntry * nx = en->next;
        l_remove(waiters_head, waiters_tail, en);
        waiter_cnt--;
        if (en->type == LOCK_EX) {
            owners = en;
            en->status = BBL_OWNER;
            update_retire_info(en, retired_tail);
        } else {
            update_retire_info(en, retired_tail);
            l_put_tail(retired_head, retired_tail, en);
            retired_cnt++;
            en->status = BBL_RETIRED;
        }
        grant_copy(en);
        if (en->txn == requester)
            has = true;
        else
            bb_man.wake(en->txn, by ? by->get_thd_id() : 0);
        if (en->type == LOCK_EX)
            break;
        en = nx;
    }
    return has;
}

// Remove `en` from the retired list. An aborting write rolls the tuple back to its pre-image and aborts everything
// after it (they saw its data). Returns the entry to continue scanning with.
BBLockEntry * Row_bamboo::rm_from_retired(BBLockEntry * en, bool is_abort, TxnManager * by) {
    if (is_abort && en->type == LOCK_EX) {
        _row->copy(en->orig_data);
        ver = en->ver_before;
        return remove_descendants(en, by);
    }
    if (!is_abort && !en->is_cohead)
        bb_man.count(by, BB_S_INV_ROLLBACK);   // committing an entry that still has uncommitted predecessors
    BBLockEntry * nx = en->next;
    update_entry(en, by);
    l_remove(retired_head, retired_tail, en);
    retired_cnt--;
    en->status = BBL_DROPPED;
    return nx;
}

// `en` leaves the retired list without aborting others: entries that only waited for it become coheads.
void Row_bamboo::update_entry(BBLockEntry * en, TxnManager * by) {
    if (!en->next && !owners)
        return;
    if (en->type == LOCK_SH) {
        // the only cohead reader at the head: the writer right after it (or the owner) becomes cohead
        if (en->is_cohead && !en->prev) {
            BBLockEntry * n = en->next;
            if (n) {
                if (n->type == LOCK_EX)
                    dec_barrier(n, by);
            } else if (owners) {
                dec_barrier(owners, by);
            }
        }
        return;
    }
    // a writer (a cohead): every reader up to the next writer, or that writer, becomes cohead
    BBLockEntry * n = en->next;
    bool updated = false;
    while (n) {
        if (n->type == LOCK_EX) {
            if (!updated) {
                updated = true;
                dec_barrier(n, by);
            }
            break;
        }
        updated = true;
        dec_barrier(n, by);
        n = n->next;
    }
    if (!updated && owners)
        dec_barrier(owners, by);
}

BBLockEntry * Row_bamboo::remove_descendants(BBLockEntry * en, TxnManager * by) {
    BBLockEntry * prev = en->prev;
    retired_tail = prev;
    if (prev) prev->next = NULL; else retired_head = NULL;
    while (en) {
        BBLockEntry * nx = en->next;
        bb_man.wound(en->txn, by, true);
        retired_cnt--;
        en->status = BBL_DROPPED;
        en->next = en->prev = NULL;
        en = nx;
    }
    if (owners) {
        bb_man.wound(owners->txn, by, true);
        owners->status = BBL_DROPPED;
        owners->next = owners->prev = NULL;
        owners = NULL;
    }
    return NULL;
}

RC Row_bamboo::lock_retire(BBLockEntry * e) {
    RC rc = RCOK;
    lock();
    if (e->status == BBL_OWNER) {
        owners = NULL;
        l_put_tail(retired_head, retired_tail, e);
        retired_cnt++;
        e->status = BBL_RETIRED;
        _row->copy(e->data);       // dirty write becomes visible
        ver = e->stamp;
        bring_next(NULL, e->txn);
    } else {
        rc = Abort;                // wounded / cascaded meanwhile
    }
    unlock();
    return rc;
}

void Row_bamboo::lock_release(BBLockEntry * e, RC rc) {
    lock();
    if (e->status == BBL_RETIRED) {
        rm_from_retired(e, rc == Abort, e->txn);
    } else if (e->status == BBL_OWNER) {
        owners = NULL;
        if (rc != Abort && e->type == LOCK_EX) {
            _row->copy(e->data);   // committed without retiring (last delta of the txn)
            ver = e->stamp;
        }
    } else if (e->status == BBL_WAITER) {
        l_remove(waiters_head, waiters_tail, e);
        waiter_cnt--;
    }
    e->status = BBL_DROPPED;
    e->next = e->prev = NULL;
    if (!owners)
        bring_next(NULL, e->txn);
    unlock();
}

static void bb_dump_list(FILE * f, uint64_t key, const char * name, BBLockEntry * en, bool one) {
    for (; en; en = (one ? NULL : en->next))
        fprintf(f, "E %lu %s %lu %lu %s %d\n", key, name, en->txn->get_txn_id(), en->txn->get_timestamp(),
                en->type == LOCK_EX ? "W" : "R", (int) en->is_cohead);
}

void Row_bamboo::dump(FILE * f) {
    uint64_t key = _row->get_primary_key();
    fprintf(f, "R %lu\n", key);
    bb_dump_list(f, key, "ret", retired_head, false);
    bb_dump_list(f, key, "own", owners, true);
    bb_dump_list(f, key, "wait", waiters_head, false);
}

#endif
