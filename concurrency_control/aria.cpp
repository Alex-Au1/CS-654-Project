#include "global.h"
#if CC_ALG == ARIA
#include "helper.h"
#include "txn.h"
#include "row.h"
#include "query.h"
#include "message.h"
#include "msg_queue.h"
#include "work_queue.h"
#include "sim_manager.h"
#include "row_aria.h"
#include "aria.h"

#include <algorithm>
#include <sched.h>
#if ARIA_VERIFY
#include <sys/stat.h>
#endif

Aria aria_man;
UInt32 g_aria_batch_size = ARIA_BATCH_SIZE;
bool g_aria_reorder = ARIA_REORDER;
bool g_aria_retry_first = true;

#if ARIA_VERIFY
// One record per access of a committed txn, per node: the checker (build/tools/src/AriaVerify.py) rebuilds the
// precedence graph from them.
struct AriaVerifyRec {
    uint64_t txn_id;    // Deneva txn id (same on every node)
    uint64_t ts;        // Aria stamp: read-only bit | epoch | tid
    uint64_t row;       // row address on this node
    uint64_t node_type; // node << 8 | access type (RD / WR)
    uint64_t ver;       // stamp of the write this access read (0 = loaded value)
};
static std::vector<AriaVerifyRec> verify_log[AR_MAX_THREADS];
#endif

void Aria::init() {
    _epoch.store(0);
    _exec_left.store(0);
    _commit_left.store(0);
    pthread_mutex_init(&_latch, NULL);
    memset(_thd, 0, sizeof(_thd));
    printf("Aria: batch size %u per server, reordering %d, retry first %d, read-only optimization %d, verify %d\n",
           g_aria_batch_size, (int)g_aria_reorder, (int)g_aria_retry_first, (int)ARIA_READ_ONLY_OPT, (int)ARIA_VERIFY);
    fflush(stdout);
}

void Aria::count(uint64_t thd_id, AriaStat s, uint64_t n) {
    if (simulation->is_warmup_done())
        _thd[thd_id % AR_MAX_THREADS].stats[s] += n;
}

void Aria::count_invariant() {
    __sync_fetch_and_add(&_thd[0].stats[AR_INVARIANT], 1);
}

void Aria::enqueue_new(Message * msg) {
    pthread_mutex_lock(&_latch);
    _pending.push_back(msg);
    pthread_mutex_unlock(&_latch);
}

void Aria::on_done(Message * msg) {
    pthread_mutex_lock(&_latch);
    _done[msg->get_txn_id()]++;
    pthread_mutex_unlock(&_latch);
    Message::release_message(msg);
}

uint64_t Aria::stamp(uint64_t tid, bool readonly) {
    return aria_stamp(_epoch.load(), tid, ARIA_READ_ONLY_OPT && readonly);
}

void Aria::wait_zero(std::atomic<int64_t> & left) {
    while (left.load() > 0 && !simulation->is_done())
        sched_yield();
}

// Tell every other server this node reached `code` (epoch * 2 + phase), then wait for all of them.
void Aria::barrier(uint64_t thd_id, uint64_t code) {
    for (uint64_t n = 0; n < g_node_cnt; n++) {
        if (n == g_node_id)
            continue;
        Message * msg = Message::create_message(RDONE);
        msg->txn_id = code;
        msg_queue.enqueue(thd_id, msg, n);
    }
    while (!simulation->is_done()) {
        pthread_mutex_lock(&_latch);
        bool all = _done[code] >= g_node_cnt - 1;
        if (all)
            _done.erase(code);
        pthread_mutex_unlock(&_latch);
        if (all)
            return;
        sched_yield();
    }
}

void Aria::run(uint64_t thd_id) {
    std::vector<Message *> fresh;
    std::vector<std::pair<uint64_t, uint64_t> > retries;
    while (!simulation->is_done()) {
        uint64_t epoch = _epoch.load() + 1;
        assert(epoch < (1ull << 23));

        // Form the batch: last batch's aborted txns first, in their TID order, then new client txns.
        fresh.clear();
        retries.clear();
        pthread_mutex_lock(&_latch);
        retries.swap(_retry);
        std::sort(retries.begin(), retries.end());
        uint64_t room = retries.size() < g_aria_batch_size ? g_aria_batch_size - retries.size() : 0;
        while (fresh.size() < room && !_pending.empty()) {
            fresh.push_back(_pending.front());
            _pending.pop_front();
        }
        pthread_mutex_unlock(&_latch);
        uint64_t n = retries.size() + fresh.size();
        if (n == 0)
            usleep(20);   // idle (start-up / no client load): do not flood the other servers with barriers
        count(thd_id, AR_EPOCHS);
        count(thd_id, AR_BATCH_TXNS, n);
        count(thd_id, AR_RETRIES, retries.size());

        // Execution phase.
        uint64_t t0 = get_sys_clock();
        _batch_txn.assign(n, UINT64_MAX);
        _epoch.store(epoch);
        _exec_left.store(n);
        uint64_t idx = 0;
        for (uint64_t i = 0; i < retries.size(); i++, idx++) {
            Message * msg = Message::create_message(RTXN);
            msg->txn_id = retries[i].second;
            msg->batch_id = idx * g_node_cnt + g_node_id + 1;   // tid
            _batch_txn[idx] = msg->txn_id;
            work_queue.enqueue(thd_id, msg, false);
        }
        for (uint64_t i = 0; i < fresh.size(); i++, idx++) {
            fresh[i]->batch_id = idx * g_node_cnt + g_node_id + 1;
            if (fresh[i]->rtype == RTXN)   // an aborted txn requeued at the back (-arf0)
                _batch_txn[idx] = fresh[i]->txn_id;
            work_queue.enqueue(thd_id, fresh[i], false);
        }
        wait_zero(_exec_left);
        uint64_t t1 = get_sys_clock();
        barrier(thd_id, epoch * 2);
        uint64_t t2 = get_sys_clock();
        if (simulation->is_done())
            break;   // the run ended mid-batch
        count(thd_id, AR_EXEC_NS, t1 - t0);
        count(thd_id, AR_EXEC_BARRIER_NS, t2 - t1);

        // Commit phase.
        _commit_left.store(n);
        for (idx = 0; idx < n; idx++) {
            assert(_batch_txn[idx] != UINT64_MAX);
            work_queue.enqueue(thd_id, Message::create_message(_batch_txn[idx], RTXN_CONT), false);
        }
        wait_zero(_commit_left);
        if (simulation->is_done())
            break;
        uint64_t t3 = get_sys_clock();
        barrier(thd_id, epoch * 2 + 1);
        uint64_t t4 = get_sys_clock();
        count(thd_id, AR_COMMIT_NS, t3 - t2);
        count(thd_id, AR_COMMIT_BARRIER_NS, t4 - t3);
    }
}

void Aria::exec_done(TxnManager * txn) {
    uint64_t tid = aria_tid(txn->get_timestamp());
    uint64_t idx = (tid - 1 - g_node_id) / g_node_cnt;
    assert(idx < _batch_txn.size());
    _batch_txn[idx] = txn->get_txn_id();
    _exec_left.fetch_sub(1);
}

uint32_t Aria::check(TxnManager * txn) {
    uint64_t ts = txn->get_timestamp();
    if (aria_ro(ts))
        return 0;
    uint32_t flags = 0;
    for (uint64_t i = 0; i < txn->txn->accesses.size(); i++) {
        Access * a = txn->txn->accesses[i];
        flags |= a->orig_row->manager->check(a->type, ts);
    }
    return flags;
}

bool Aria::decide(TxnManager * txn) {
    uint64_t thd = txn->get_thd_id();
    uint32_t f = txn->aria_flags;
    if (aria_ro(txn->get_timestamp())) {
        count(thd, AR_COMMIT);
        count(thd, AR_RO_COMMIT);
        return true;
    }
    if (f & ARIA_WAW) {
        count(thd, AR_ABORT_WAW);
        return false;
    }
    if (g_aria_reorder ? ((f & ARIA_RAW) && (f & ARIA_WAR)) : (f & ARIA_RAW)) {
        count(thd, AR_ABORT_RAW);
        return false;
    }
    if (f & ARIA_RAW)
        count(thd, AR_REORDERED);
    count(thd, AR_COMMIT);
    return true;
}

void Aria::retry(uint64_t txn_id, uint64_t ts) {
    pthread_mutex_lock(&_latch);
    if (g_aria_retry_first) {
        _retry.push_back(std::make_pair(aria_tid(ts), txn_id));
    } else {
        // -arf0: behind every waiting client txn. The public Aria code never sets abort_lock, so its
        // cleanup_batch keeps no aborted txn: slots are refilled with fresh txns. A txn requeued here comes back
        // many batches later, which is statistically the same, and Deneva's client still gets its answer.
        Message * msg = Message::create_message(RTXN);
        msg->txn_id = txn_id;
        _pending.push_back(msg);
    }
    pthread_mutex_unlock(&_latch);
}

void Aria::finished() {
    _commit_left.fetch_sub(1);
}

void Aria::print() {
    uint64_t t[AR_NUM_STATS] = {0};
    for (uint64_t i = 0; i < AR_MAX_THREADS; i++)
        for (int s = 0; s < AR_NUM_STATS; s++)
            t[s] += _thd[i].stats[s];
    printf("[aria] epochs=%lu,batch_txns=%lu,retries=%lu,commits=%lu,ro_commits=%lu,reordered=%lu,abort_waw=%lu,"
           "abort_raw=%lu,invariant=%lu,exec_s=%f,exec_barrier_s=%f,commit_s=%f,commit_barrier_s=%f\n",
           t[AR_EPOCHS], t[AR_BATCH_TXNS], t[AR_RETRIES], t[AR_COMMIT], t[AR_RO_COMMIT], t[AR_REORDERED],
           t[AR_ABORT_WAW], t[AR_ABORT_RAW], t[AR_INVARIANT], (double)t[AR_EXEC_NS] / BILLION,
           (double)t[AR_EXEC_BARRIER_NS] / BILLION, (double)t[AR_COMMIT_NS] / BILLION,
           (double)t[AR_COMMIT_BARRIER_NS] / BILLION);
    fflush(stdout);
}

#if ARIA_VERIFY
void Aria::log_commit(TxnManager * txn) {
    std::vector<AriaVerifyRec> & log = verify_log[txn->get_thd_id() % AR_MAX_THREADS];
    for (uint64_t i = 0; i < txn->txn->accesses.size(); i++) {
        Access * a = txn->txn->accesses[i];
        AriaVerifyRec r;
        r.txn_id = txn->get_txn_id();
        r.ts = txn->get_timestamp();
        r.row = (uint64_t)a->orig_row;
        r.node_type = ((uint64_t)g_node_id << 8) | (uint64_t)a->type;
        r.ver = a->aria_ver;
        log.push_back(r);
    }
}

void Aria::dump_verify_log() {
    mkdir(ARIA_VERIFY_DIR, 0777);
    char path[256];
    snprintf(path, sizeof(path), "%s/node%u.bin", ARIA_VERIFY_DIR, g_node_id);
    FILE * f = fopen(path, "wb");
    uint64_t recs = 0;
    if (f) {
        for (uint64_t i = 0; i < AR_MAX_THREADS; i++) {
            if (!verify_log[i].empty())
                fwrite(verify_log[i].data(), sizeof(AriaVerifyRec), verify_log[i].size(), f);
            recs += verify_log[i].size();
        }
        fclose(f);
    }
    printf("[aria_verify] wrote %lu records to %s\n", recs, f ? path : "(open failed)");
    fflush(stdout);
}
#endif

#endif // CC_ALG == ARIA
