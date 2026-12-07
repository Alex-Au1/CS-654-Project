/*
   Bamboo (Guo et al., SIGMOD 2021) ported to Deneva, plus distributed Wound-Wait (the same machinery without
   retiring). Design and the changes to Bamboo for the distributed setting: AI-Agent-Help/deneva-bamboo-port/.

   Txn-level machinery shared by BAMBOO and WOUND_WAIT:
     - every node keeps one TxnManager per txn part; its bb_state word packs
         [attempt : 24 | commit barrier count : 38 | status : 2]
       status RUNNING -> ABORTED (wounded / cascaded / voted no), RUNNING -> PREPARED (participant voted yes) or
       RUNNING -> COMMITTED (coordinator decided commit). Only RUNNING parts can be wounded (C4).
     - static timestamps: one get_next_ts() at the txn's first start, kept across restarts, sent in every RQRY (C2).
     - parking instead of spinning (C1): bb_park 0 = idle, 1 = parked, 2 = woken (an RBB_WAKE message is queued).
       Whoever makes a parked txn runnable (lock grant, abort, barrier reaching 0) CASes 1 -> 2 and enqueues
       RBB_WAKE(txn_id, attempt); the handler CASes 2 -> 0 and dispatches on bb_wait_kind.
     - wounds across nodes (C3/C4): RWOUND(txn_id, attempt) to the txn's home node, which aborts it if it has
       not decided commit yet.
*/
#ifndef _BAMBOO_H_
#define _BAMBOO_H_

#include "global.h"

class TxnManager;
class row_t;
class Message;

#if CC_ALG == BAMBOO || CC_ALG == WOUND_WAIT

#ifndef BB_VERIFY
#define BB_VERIFY false
#endif
#define BB_VERIFY_DIR "/deneva/results/bamboo_verify"

// status
#define BB_RUNNING   0UL
#define BB_ABORTED   1UL
#define BB_PREPARED  2UL
#define BB_COMMITTED 3UL
#define BB_ONE       (1UL << 2)
#define BB_ST(s)     ((s) & 3UL)
#define BB_CNT(s)    (((s) >> 2) & ((1UL << 38) - 1))
#define BB_ATT(s)    ((s) >> 40)
#define BB_MK(att, st) ((((uint64_t)(att)) << 40) | (st))

// what a parked txn waits for
enum BBWait { BBW_NONE = 0, BBW_LOCK, BBW_PREPARE, BBW_COMMIT, BBW_VOTES };

// coordinator phases
enum BBPhase { BBP_EXEC = 0, BBP_VOTES, BBP_COMMIT_WAIT, BBP_FIN };

enum BBLockStatus { BBL_DROPPED = 0, BBL_WAITER, BBL_OWNER, BBL_RETIRED };

// A lock request of one access. Allocated per request, freed when the access is released.
struct BBLockEntry {
    TxnManager * txn;
    lock_t type;
    BBLockStatus status;
    bool is_cohead;          // BAMBOO: no uncommitted conflicting entry before this one
    BBLockEntry * next;
    BBLockEntry * prev;
    row_t * row;
    row_t * data;            // what the txn reads / writes: a copy taken when the lock is granted
    row_t * orig_data;       // WR: pre-image for rollback (BAMBOO); also what an older reader slotting in before it reads
    uint64_t ver_before;     // BB_VERIFY: version in the tuple when the lock was granted (WR: the version overwritten)
    uint64_t ver_read;       // BB_VERIFY: version this access read
    uint64_t stamp;          // version id this entry writes: txn_id << 20 | attempt
};

// Counters printed in the [bamboo] summary line (measured window).
enum BambooStat {
    BB_S_WOUNDS = 0,         // wounds that aborted a running part (incl. the requester's own on another row)
    BB_S_WOUND_PROTECTED,    // wound refused: victim prepared / committed (the wounder waits)
    BB_S_WOUND_REQ,          // RWOUND requests sent for a prepared younger txn (C4)
    BB_S_NOTIFY,             // RWOUND notifications sent for an aborted idle remote part (C3)
    BB_S_RWOUND_APPLIED,     // RWOUND that aborted this (home) txn
    BB_S_RWOUND_STALE,       // RWOUND for an unknown txn / old attempt / decided txn
    BB_S_CASCADE,            // parts aborted by a cascading abort
    BB_S_RETIRES,            // writes retired
    BB_S_RAW_READS,          // reads that slotted in before a younger running writer (read its pre-image)
    BB_S_LOCK_WAITS,         // lock requests that parked
    BB_S_BARRIER_WAITS,      // commit / prepare waits on the commit barrier
    BB_S_EARLY_ABORT,        // coordinator aborted while waiting for votes (C4)
    BB_S_WAKE_STALE,         // RBB_WAKE dropped (already handled)
    BB_S_INV_ROLLBACK,       // invariant: rollback / commit on a tuple in an impossible state (must stay 0)
    BB_S_INV_BARRIER,        // invariant: barrier underflow (must stay 0)
    BB_S_INV_PREPARED,       // invariant: a prepared / committed part was cascaded (must stay 0)
    BB_NUM_STATS
};
#define BB_MAX_THREADS 256

class Bamboo {
public:
    void init();
    // new attempt of this part (coordinator: at (re)start; participant: on RQRY of a new attempt)
    void begin(TxnManager * txn, uint64_t attempt);
    uint64_t stamp(TxnManager * txn);
    bool is_aborted(TxnManager * txn);
    uint64_t status(TxnManager * txn);

    // Wound / cascade `victim` (called under a row latch by `by`, or with by == NULL).
    // Returns BB_ABORTED if the victim's part is (now) aborted, else BB_PREPARED / BB_COMMITTED (protected).
    uint64_t wound(TxnManager * victim, TxnManager * by, bool cascade);

    // An older txn waits for / depends on a protected younger one: ask the victim's coordinator to abort it (C4).
    void request_wound(TxnManager * victim, TxnManager * by);

    // commit barrier (BAMBOO)
    void inc_self(TxnManager * txn);              // own entry joined behind a conflict
    bool inc_if_running(TxnManager * txn);        // someone slots in before this txn's entry
    void undo_inc(TxnManager * txn);
    void dec(TxnManager * txn, TxnManager * by);  // an entry became cohead

    // RUNNING -> to (PREPARED or COMMITTED) when the barrier is 0. Abort / WAIT (barrier > 0) / RCOK.
    RC try_finish(TxnManager * txn, uint64_t to);

    // parking
    void park(TxnManager * txn, BBWait kind);
    void unpark(TxnManager * txn);                // the txn proceeds by itself; a queued wake becomes stale
    bool wake(TxnManager * txn, uint64_t thd_id); // parked -> woken + RBB_WAKE
    bool take_wake(TxnManager * txn);             // RBB_WAKE handler: woken -> idle

    // accesses
    RC get_row(row_t * row, access_t type, TxnManager * txn, row_t *& out);
    void get_row_post_wait(TxnManager * txn, row_t *& out);
    bool wait_granted(TxnManager * txn);          // the parked lock request left the waiter list
    void release(TxnManager * txn, BBLockEntry * e, RC rc);
    void release_wait_entry(TxnManager * txn);    // drop a pending (parked) lock request
    RC retire(TxnManager * txn, BBLockEntry * e); // BAMBOO: make a write visible early
    BBLockEntry * new_entry(TxnManager * txn, row_t * row, lock_t type);
    void free_entry(BBLockEntry * e);

    // messages
    void send_rwound(TxnManager * victim, TxnManager * by);
    void on_rwound(uint64_t thd_id, Message * msg);   // home node, any worker (not exclusive)

    void count(TxnManager * txn, BambooStat s);
    void count_thd(uint64_t thd_id, BambooStat s);
    void print();
#if BB_VERIFY
    void log_commit(TxnManager * txn);
    void dump_verify_log();
#endif
private:
    struct alignas(64) PerThread {
        uint64_t stats[BB_NUM_STATS];
    };
    PerThread _thd[BB_MAX_THREADS];
};

extern Bamboo bb_man;
extern double g_bb_last_retire;   // delta

#endif
#endif
