/*
   Bamboo / distributed Wound-Wait in Deneva: txn-level machinery (see bamboo.h and
   AI-Agent-Help/deneva-bamboo-port/).
*/
#include "global.h"
#include "helper.h"
#include "bamboo.h"

#if CC_ALG == BAMBOO || CC_ALG == WOUND_WAIT

#include "txn.h"
#include "row.h"
#include "message.h"
#include "msg_queue.h"
#include "work_queue.h"
#include "txn_table.h"
#include "mem_alloc.h"
#if CC_ALG == BAMBOO
#include "row_bamboo.h"
#else
#include "row_ww.h"
#endif
#include <sys/stat.h>
#include <vector>

Bamboo bb_man;
double g_bb_last_retire = BB_LAST_RETIRE;

#if BB_VERIFY
static std::vector<uint64_t> * verify_log[BB_MAX_THREADS];
static pthread_mutex_t verify_latch = PTHREAD_MUTEX_INITIALIZER;
#define BB_VERIFY_WRITE (1UL << 63)
#endif

void Bamboo::init() {
    memset(_thd, 0, sizeof(_thd));
#if BB_VERIFY
    for (uint64_t i = 0; i < BB_MAX_THREADS; i++)
        verify_log[i] = new std::vector<uint64_t>();
#endif
}

void Bamboo::begin(TxnManager * txn, uint64_t attempt) {
    txn->bb_attempt = attempt;
    txn->bb_state = BB_MK(attempt, BB_RUNNING);
    txn->bb_park = 0;
    txn->bb_wait_kind = BBW_NONE;
    txn->bb_wait_entry = NULL;
    txn->bb_cur_entry = NULL;
    txn->bb_req_sent = 0;
    txn->bb_phase = BBP_EXEC;
    txn->bb_fin_done = false;
    txn->bb_valid = true;
}

uint64_t Bamboo::stamp(TxnManager * txn) {
    // txn_id + 1: version 0 means "the loaded value", so txn 0 must not stamp 0
    return ((txn->get_txn_id() + 1) << 20) | (txn->bb_attempt & ((1UL << 20) - 1));
}

bool Bamboo::is_aborted(TxnManager * txn) {
    return BB_ST(txn->bb_state) == BB_ABORTED;
}

uint64_t Bamboo::status(TxnManager * txn) {
    return BB_ST(txn->bb_state);
}

uint64_t Bamboo::wound(TxnManager * victim, TxnManager * by, bool cascade) {
    while (true) {
        uint64_t s = victim->bb_state;
        uint64_t st = BB_ST(s);
        if (st == BB_ABORTED)
            return BB_ABORTED;
        if (st != BB_RUNNING) {
            // prepared (participant voted yes) or committed (coordinator decided): cannot be aborted here
            if (by) count(by, cascade ? BB_S_INV_PREPARED : BB_S_WOUND_PROTECTED);
            return st;
        }
        if (ATOM_CAS(victim->bb_state, s, (s & ~3UL) | BB_ABORTED))
            break;
    }
    if (by) count(by, cascade ? BB_S_CASCADE : BB_S_WOUNDS);
    uint64_t thd = by ? by->get_thd_id() : 0;
    // A parked part notices by itself (its wake replies Abort / votes no). An idle remote part must tell its
    // coordinator (C3); a home part notices at its next step.
    if (!wake(victim, thd) && !IS_LOCAL(victim->get_txn_id()))
        send_rwound(victim, by);
    return BB_ABORTED;
}

void Bamboo::request_wound(TxnManager * victim, TxnManager * by) {
#if CC_ALG == BAMBOO
    // C4: only a participant part can be prepared-but-undecided; a coordinator that is COMMITTED has decided.
    if (BB_ST(victim->bb_state) != BB_PREPARED || IS_LOCAL(victim->get_txn_id()))
        return;
    if (!ATOM_CAS(victim->bb_req_sent, 0, 1))
        return;
    if (by) count(by, BB_S_WOUND_REQ);
    send_rwound(victim, by);
#endif
}

void Bamboo::inc_self(TxnManager * txn) {
    ATOM_ADD(txn->bb_state, BB_ONE);
}

bool Bamboo::inc_if_running(TxnManager * txn) {
    while (true) {
        uint64_t s = txn->bb_state;
        if (BB_ST(s) != BB_RUNNING)
            return false;
        if (ATOM_CAS(txn->bb_state, s, s + BB_ONE))
            return true;
    }
}

void Bamboo::undo_inc(TxnManager * txn) {
    ATOM_SUB(txn->bb_state, BB_ONE);
}

void Bamboo::dec(TxnManager * txn, TxnManager * by) {
    uint64_t s;
    while (true) {
        s = txn->bb_state;
        if (BB_CNT(s) == 0) {
            if (by) count(by, BB_S_INV_BARRIER);
            return;
        }
        if (ATOM_CAS(txn->bb_state, s, s - BB_ONE))
            break;
    }
    s -= BB_ONE;
    if (BB_CNT(s) == 0 && BB_ST(s) == BB_RUNNING)
        wake(txn, by ? by->get_thd_id() : 0);
}

RC Bamboo::try_finish(TxnManager * txn, uint64_t to) {
    while (true) {
        uint64_t s = txn->bb_state;
        uint64_t st = BB_ST(s);
        if (st == BB_ABORTED)
            return Abort;
        if (st != BB_RUNNING)
            return RCOK;           // already prepared / committed
        if (BB_CNT(s) > 0)
            return WAIT;
        if (ATOM_CAS(txn->bb_state, s, (s & ~3UL) | to))
            return RCOK;
    }
}

void Bamboo::park(TxnManager * txn, BBWait kind) {
    txn->bb_wait_kind = kind;
    COMPILER_BARRIER
    __sync_synchronize();
    txn->bb_park = 1;
    __sync_synchronize();
}

void Bamboo::unpark(TxnManager * txn) {
    if (!ATOM_CAS(txn->bb_park, 1, 0))
        txn->bb_park = 0;   // was woken: the queued RBB_WAKE is now stale and will be dropped
    __sync_synchronize();
}

bool Bamboo::wake(TxnManager * txn, uint64_t thd_id) {
    if (!ATOM_CAS(txn->bb_park, 1, 2))
        return false;
    Message * msg = Message::create_message(txn->get_txn_id(), RBB_WAKE);
    ((BambooMessage *) msg)->attempt = txn->bb_attempt;
    work_queue.enqueue(thd_id, msg, false);
    return true;
}

bool Bamboo::take_wake(TxnManager * txn) {
    return ATOM_CAS(txn->bb_park, 2, 0);
}

void Bamboo::send_rwound(TxnManager * victim, TxnManager * by) {
    uint64_t txn_id = victim->get_txn_id();
    Message * msg = Message::create_message(txn_id, RWOUND);
    ((BambooMessage *) msg)->attempt = BB_ATT(victim->bb_state);
    if (by) count(by, BB_S_NOTIFY);
    msg_queue.enqueue(by ? by->get_thd_id() : 0, msg, GET_NODE_ID(txn_id));
}

void Bamboo::on_rwound(uint64_t thd_id, Message * msg) {
    uint64_t txn_id = msg->get_txn_id();
    uint64_t att = ((BambooMessage *) msg)->attempt;
    TxnManager * txn = txn_table.bb_lock_find(thd_id, txn_id);
    bool applied = false;
    if (txn && txn->bb_valid && txn->get_txn_id() == txn_id) {
        while (true) {
            uint64_t s = txn->bb_state;
            if (BB_ATT(s) != att || BB_ST(s) != BB_RUNNING)
                break;
            if (ATOM_CAS(txn->bb_state, s, (s & ~3UL) | BB_ABORTED)) {
                applied = true;
                break;
            }
        }
        if (applied)
            wake(txn, thd_id);
    }
    txn_table.bb_unlock(thd_id, txn_id);
    count_thd(thd_id, applied ? BB_S_RWOUND_APPLIED : BB_S_RWOUND_STALE);
}

static row_t * bb_alloc_row(row_t * like) {
    row_t * r = (row_t *) mem_allocator.alloc(sizeof(row_t));
    r->init(like->get_table(), like->get_part_id());
    return r;
}

static void bb_free_row(row_t * r) {
    if (!r) return;
    r->free_row();
    mem_allocator.free(r, sizeof(row_t));
}

BBLockEntry * Bamboo::new_entry(TxnManager * txn, row_t * row, lock_t type) {
    BBLockEntry * e = (BBLockEntry *) mem_allocator.alloc(sizeof(BBLockEntry));
    e->txn = txn;
    e->type = type;
    e->status = BBL_DROPPED;
    e->is_cohead = false;
    e->next = NULL;
    e->prev = NULL;
    e->row = row;
    e->data = bb_alloc_row(row);
#if CC_ALG == BAMBOO
    e->orig_data = (type == LOCK_EX) ? bb_alloc_row(row) : NULL;
#else
    e->orig_data = NULL;
#endif
    e->ver_before = 0;
    e->ver_read = 0;
    e->stamp = stamp(txn);
    return e;
}

void Bamboo::free_entry(BBLockEntry * e) {
    bb_free_row(e->data);
    bb_free_row(e->orig_data);
    mem_allocator.free(e, sizeof(BBLockEntry));
}

RC Bamboo::get_row(row_t * row, access_t type, TxnManager * txn, row_t *& out) {
    lock_t lt = (type == RD || type == SCAN) ? LOCK_SH : LOCK_EX;
    out = NULL;
    if (is_aborted(txn))
        return Abort;
    BBLockEntry * e = new_entry(txn, row, lt);
    RC rc = row->manager->lock_get(lt, txn, e);
    if (rc == RCOK) {
        out = e->data;
        txn->bb_cur_entry = e;
        return RCOK;
    }
    if (rc == Abort) {
        free_entry(e);
        return Abort;
    }
    // WAIT: lock_get parked the txn under the row latch (so no grant is lost). A wound may have raced with it.
    count(txn, BB_S_LOCK_WAITS);
    if (is_aborted(txn) && ATOM_CAS(txn->bb_park, 1, 0)) {
        release_wait_entry(txn);
        return Abort;
    }
    return WAIT;
}

bool Bamboo::wait_granted(TxnManager * txn) {
    BBLockEntry * e = txn->bb_wait_entry;
    return e && e->status != BBL_WAITER;
}

void Bamboo::get_row_post_wait(TxnManager * txn, row_t *& out) {
    BBLockEntry * e = txn->bb_wait_entry;
    // Granted, or dropped by a wound that raced with this wake (wound() sets ABORTED before the row drops the
    // entry, so the txn then sees Abort at its next step; releasing a DROPPED entry is a no-op).
    assert(e && e->status != BBL_WAITER && (e->status != BBL_DROPPED || is_aborted(txn)));
    txn->bb_wait_entry = NULL;
    txn->bb_cur_entry = e;
    out = e->data;   // copied when the lock was granted (Row_*::bring_next)
}

void Bamboo::release(TxnManager * txn, BBLockEntry * e, RC rc) {
    e->row->manager->lock_release(e, rc);
    free_entry(e);
}

void Bamboo::release_wait_entry(TxnManager * txn) {
    BBLockEntry * e = txn->bb_wait_entry;
    if (!e) return;
    txn->bb_wait_entry = NULL;
    release(txn, e, Abort);
}

RC Bamboo::retire(TxnManager * txn, BBLockEntry * e) {
#if CC_ALG == BAMBOO
    if (e->type != LOCK_EX)
        return RCOK;   // reads are retired when acquired
    RC rc = e->row->manager->lock_retire(e);
    if (rc == RCOK)
        count(txn, BB_S_RETIRES);
    return rc;
#else
    return RCOK;
#endif
}

void Bamboo::count(TxnManager * txn, BambooStat s) {
    count_thd(txn->get_thd_id(), s);
}

void Bamboo::count_thd(uint64_t thd_id, BambooStat s) {
    if (simulation->is_warmup_done())
        _thd[thd_id % BB_MAX_THREADS].stats[s]++;
}

void Bamboo::print() {
    uint64_t t[BB_NUM_STATS] = {0};
    for (uint64_t i = 0; i < BB_MAX_THREADS; i++)
        for (int s = 0; s < BB_NUM_STATS; s++)
            t[s] += _thd[i].stats[s];
    printf("[bamboo] alg=%s,delta=%g,wounds=%lu,wound_protected=%lu,wound_req=%lu,notify=%lu,rwound_applied=%lu,"
           "rwound_stale=%lu,cascade=%lu,retires=%lu,raw_reads=%lu,lock_waits=%lu,barrier_waits=%lu,"
           "early_abort=%lu,wake_stale=%lu,inv_rollback=%lu,inv_barrier=%lu,inv_prepared=%lu\n",
           CC_ALG == BAMBOO ? "BAMBOO" : "WOUND_WAIT", g_bb_last_retire,
           t[BB_S_WOUNDS], t[BB_S_WOUND_PROTECTED], t[BB_S_WOUND_REQ], t[BB_S_NOTIFY], t[BB_S_RWOUND_APPLIED],
           t[BB_S_RWOUND_STALE], t[BB_S_CASCADE], t[BB_S_RETIRES], t[BB_S_RAW_READS], t[BB_S_LOCK_WAITS],
           t[BB_S_BARRIER_WAITS], t[BB_S_EARLY_ABORT], t[BB_S_WAKE_STALE], t[BB_S_INV_ROLLBACK],
           t[BB_S_INV_BARRIER], t[BB_S_INV_PREPARED]);
    fflush(stdout);
}

#if BB_VERIFY
// One record per committed part: [stamp, n] then n x [key | WR bit, version read (RD) / overwritten (WR)].
// A WR installs version `stamp`. Every node logs its own parts; the checker merges them by stamp.
void Bamboo::log_commit(TxnManager * txn) {
    std::vector<uint64_t> * log = verify_log[txn->get_thd_id() % BB_MAX_THREADS];
    uint64_t n = txn->txn->accesses.size();
    log->push_back(stamp(txn));
    log->push_back(n);
    for (uint64_t i = 0; i < n; i++) {
        Access * a = txn->txn->accesses[i];
        BBLockEntry * e = (BBLockEntry *) a->bb_entry;
        uint64_t key = a->orig_row->get_primary_key();
        if (a->type == WR)
            log->push_back(key | BB_VERIFY_WRITE);
        else
            log->push_back(key);
        log->push_back(a->type == WR ? e->ver_before : e->ver_read);
    }
}

void Bamboo::dump_verify_log() {
    pthread_mutex_lock(&verify_latch);
    mkdir(BB_VERIFY_DIR, 0777);
    char path[256];
    snprintf(path, sizeof(path), "%s/node%u.bin", BB_VERIFY_DIR, g_node_id);
    FILE * f = fopen(path, "wb");
    uint64_t words = 0;
    if (f) {
        for (uint64_t i = 0; i < BB_MAX_THREADS; i++) {
            std::vector<uint64_t> * log = verify_log[i];
            if (!log->empty())
                fwrite(log->data(), sizeof(uint64_t), log->size(), f);
            words += log->size();
        }
        fclose(f);
    }
    printf("[bamboo-verify] wrote %lu words to %s (%s)\n", words, path, f ? "ok" : "FAILED");
    fflush(stdout);
    pthread_mutex_unlock(&verify_latch);
}
#endif

#endif
