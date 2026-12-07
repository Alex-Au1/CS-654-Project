/*
   Aria (Lu, Yu, Cao, Madden, VLDB 2020) ported to Deneva: batch loop and transaction-level logic.

   Port of aria/protocol/Aria (AriaManager.h, AriaExecutor.h, Aria.h), mapped onto Deneva's execution model
   (a txn runs on its home node, remote accesses go to the owner node as RQRY and keep a TxnManager there;
   RPREPARE / RACK_PREP / RFIN / RACK_FIN between home node and participants):
     - batching: each server collects client txns into a batch of up to g_aria_batch_size; txns aborted in the
       previous batch go first (Aria's cleanup_batch). TID = index * node_cnt + node_id + 1 (as Aria).
     - execution phase: every txn runs against the batch snapshot (rows are only written in the commit phase);
       writes go to a private copy. Each access reserves its tuple at the tuple's owner (read reservation for
       every access, write reservation for writes): the smallest TID of the batch wins.
     - barrier 1 (all servers): every txn of the batch on every node has finished execution.
     - commit phase: each node checks its own accesses (RAW: a smaller TID wrote a tuple it read; WAW / WAR: a
       smaller TID wrote / read a tuple it writes); participants return their flags in RACK_PREP. The home node
       decides (Aria's commit rule, with deterministic reordering): abort on WAW, or on RAW && WAR (without
       reordering: on RAW); RFIN installs or drops the writes everywhere.
     - barrier 2 (all servers): every txn of the batch is committed or queued for the next batch.
   The loop runs on the abort thread (aborted txns never go through Deneva's abort queue / back-off).
   Read-only txns (Aria's read-only optimization) skip reservations and checks and always commit.
*/
#ifndef _ARIA_H_
#define _ARIA_H_

#include "global.h"
#include <atomic>
#include <map>
#include <deque>
#include <vector>
#include <pthread.h>

class TxnManager;
class Message;

#ifndef ARIA_BATCH_SIZE
#define ARIA_BATCH_SIZE 1000
#endif
#ifndef ARIA_REORDER
#define ARIA_REORDER true
#endif
#ifndef ARIA_READ_ONLY_OPT
#define ARIA_READ_ONLY_OPT true
#endif
#ifndef ARIA_VERIFY
#define ARIA_VERIFY false
#endif
#define ARIA_VERIFY_DIR "/deneva/results/aria_verify"

extern UInt32 g_aria_batch_size;
extern bool g_aria_reorder; 
extern bool g_aria_retry_first;

// Conflict flags of a txn (OR over its accesses on every node).
#define ARIA_RAW 1u
#define ARIA_WAR 2u
#define ARIA_WAW 4u

// Txn stamp (kept in Transaction::timestamp and sent in RQRY): [read-only (1) | epoch (23) | tid (40)].
#define ARIA_TID_BITS 40
static inline uint64_t aria_stamp(uint64_t epoch, uint64_t tid, bool ro) {
    return ((uint64_t)ro << 63) | (epoch << ARIA_TID_BITS) | tid;
}
static inline uint64_t aria_epoch(uint64_t ts) { return (ts >> ARIA_TID_BITS) & ((1ull << 23) - 1); }
static inline uint64_t aria_tid(uint64_t ts) { return ts & ((1ull << ARIA_TID_BITS) - 1); }
static inline bool aria_ro(uint64_t ts) { return ts >> 63; }
static inline uint64_t aria_key(uint64_t ts) { return ts & ~(1ull << 63); }

// Counters printed in the [aria] summary line (measured window only).
enum AriaStat {
    AR_EPOCHS = 0,       // batches run
    AR_BATCH_TXNS,       // txn executions (batch slots used)
    AR_RETRIES,          // of which re-runs of txns aborted in the previous batch
    AR_COMMIT,           // committed (home node)
    AR_RO_COMMIT,        //   of which read-only (no reservations / checks)
    AR_REORDERED,        //   of which committed thanks to deterministic reordering (RAW but no WAR)
    AR_ABORT_WAW,        // aborted: a smaller TID writes a tuple it writes
    AR_ABORT_RAW,        // aborted: RAW and WAR with reordering (RAW without reordering)
    AR_INVARIANT,        // a reservation from a newer epoch was seen (must stay 0)
    AR_EXEC_NS,          // epoch thread: time in execution phases
    AR_EXEC_BARRIER_NS,  //   waiting for the other servers to finish execution
    AR_COMMIT_NS,        // time in commit phases
    AR_COMMIT_BARRIER_NS,//   waiting for the other servers to finish commit
    AR_NUM_STATS
};

#define AR_MAX_THREADS 256

class Aria {
public:
    void init();
    // The batch loop (on the abort thread).
    void run(uint64_t thd_id);
    // A new client txn (input threads): waits for the next batch.
    void enqueue_new(Message * msg);
    // RDONE barrier message from another server (input threads).
    void on_done(Message * msg);

    // Stamp of a txn starting in the current batch with the given tid.
    uint64_t stamp(uint64_t tid, bool readonly);
    // Home node: the txn finished its execution phase (all remote parts answered).
    void exec_done(TxnManager * txn);
    // Commit phase: flags of the accesses this node holds for txn.
    uint32_t check(TxnManager * txn);
    // Home node: commit (true) or abort, from txn->aria_flags.
    bool decide(TxnManager * txn);
    // Home node: an aborted txn goes to the next batch (in TID order, before new txns).
    void retry(uint64_t txn_id, uint64_t ts);
    // Home node: commit-phase work for one txn is over (committed and answered, or queued for retry).
    void finished();

    void count(uint64_t thd_id, AriaStat s, uint64_t n = 1);
    void count_invariant();
    void print();
#if ARIA_VERIFY
    // Log the accesses this node held for a committed txn (before they are installed / released).
    void log_commit(TxnManager * txn);
    void dump_verify_log();
#endif

private:
    void barrier(uint64_t thd_id, uint64_t code);
    void wait_zero(std::atomic<int64_t> & left);

    std::atomic<uint64_t> _epoch;
    std::atomic<int64_t> _exec_left;
    std::atomic<int64_t> _commit_left;
    std::vector<uint64_t> _batch_txn;            // txn_id per batch slot (index = (tid - 1) / node_cnt)

    pthread_mutex_t _latch;                      // guards _pending, _retry, _done
    std::deque<Message *> _pending;              // client txns (CL_QRY) and, with -arf0, requeued aborted txns (RTXN)
    std::vector<std::pair<uint64_t, uint64_t> > _retry;   // (old tid, txn_id)
    std::map<uint64_t, uint64_t> _done;          // barrier code -> RDONE messages received

    struct alignas(64) PerThread {
        uint64_t stats[AR_NUM_STATS];
    };
    PerThread _thd[AR_MAX_THREADS];
};

extern Aria aria_man;

#endif
