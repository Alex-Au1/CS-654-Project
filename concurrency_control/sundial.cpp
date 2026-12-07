/*
   Sundial (Yu et al., VLDB 2018) ported to Deneva: transaction-level logic. See sundial.h.
*/
#include "global.h"
#include "helper.h"
#include "txn.h"
#include "row.h"
#include "sim_manager.h"
#include "row_sundial.h"
#include "sundial.h"
#if SUNDIAL_VERIFY
#include <sys/stat.h>
#include <vector>
#endif

#if CC_ALG == SUNDIAL

Sundial sundial_man;

#if SUNDIAL_VERIFY
// Verification log, per worker thread
#define SD_VERIFY_WRITE (1UL << 63)
static std::vector<uint64_t> * verify_log[SD_MAX_THREADS];
static pthread_mutex_t verify_latch = PTHREAD_MUTEX_INITIALIZER;
#endif

void Sundial::init() {
    for (uint64_t i = 0; i < SD_MAX_THREADS; i++) {
        _thd[i].max_cts = 1;
        for (int s = 0; s < SD_NUM_STATS; s++)
            _thd[i].stats[s] = 0;
#if SUNDIAL_VERIFY
        verify_log[i] = new std::vector<uint64_t>();
#endif
    }
}

uint64_t Sundial::start_cts(uint64_t thd_id) {
    uint64_t cts = _thd[thd_id % SD_MAX_THREADS].max_cts;
    return cts > 10 ? cts - 10 : cts;
}

void Sundial::on_access(TxnManager * txn, Access * access) {
    access->sd_wts = txn->sd_wts;
    access->sd_rts = txn->sd_rts;
    uint64_t min_cts = (access->type == WR) ? access->sd_rts + 1 : access->sd_wts;
    if (min_cts > txn->commit_timestamp)
        txn->commit_timestamp = min_cts;
}

RC Sundial::validate(TxnManager * txn) {
    uint64_t commit_ts = txn->commit_timestamp;
    for (uint64_t i = 0; i < txn->txn->accesses.size(); i++) {
        Access * access = txn->txn->accesses[i];
        if (access->type == WR) {
            if (commit_ts <= access->sd_rts) {
                count(txn, SD_ABORT_URGENT);
                return Abort;
            }
            continue;
        }
        if (access->sd_rts >= commit_ts) {
            count(txn, SD_NO_RENEW);
            continue;
        }
        count(txn, SD_RENEWALS);
        if (!access->orig_row->manager->try_renew(txn, access->sd_wts, commit_ts))
            return Abort;
    }
    return RCOK;
}

void Sundial::set_commit_ts(TxnManager * txn, uint64_t commit_ts) {
    if (txn->commit_timestamp > commit_ts)
        count(txn, SD_CTS_LOWER);
    txn->commit_timestamp = commit_ts;
}

void Sundial::on_commit(TxnManager * txn) {
    uint64_t thd = txn->get_thd_id() % SD_MAX_THREADS;
    // Sundial process_commit_phase_coord: only the coordinator (not a sub-txn) advances the thread's max_cts.
    if (IS_LOCAL(txn->get_txn_id()) && txn->commit_timestamp > _thd[thd].max_cts)
        _thd[thd].max_cts = txn->commit_timestamp;
#if SUNDIAL_VERIFY
    std::vector<uint64_t> * log = verify_log[thd];
    uint64_t n = txn->txn->accesses.size();
    log->push_back(txn->commit_timestamp);
    log->push_back(txn->get_txn_id());
    log->push_back(n);
    for (uint64_t i = 0; i < n; i++) {
        Access * access = txn->txn->accesses[i];
        uint64_t id = (uint64_t) access->orig_row;
        if (access->type == WR)
            log->push_back(id | SD_VERIFY_WRITE);
        else
            log->push_back(id);
        log->push_back(access->type == WR ? 0 : access->sd_wts);
    }
#endif
}

void Sundial::count(TxnManager * txn, SundialStat s) {
    if (simulation->is_warmup_done())
        _thd[txn->get_thd_id() % SD_MAX_THREADS].stats[s]++;
}

void Sundial::print() {
    uint64_t total[SD_NUM_STATS] = {0};
    for (uint64_t i = 0; i < SD_MAX_THREADS; i++)
        for (int s = 0; s < SD_NUM_STATS; s++)
            total[s] += _thd[i].stats[s];
    printf("[sundial] renewals=%lu,no_renew=%lu,abort_rs1=%lu,abort_rs2=%lu,abort_rs3=%lu,abort_ws=%lu,"
           "abort_urgent=%lu,lock_waits=%lu,cts_lower=%lu\n",
           total[SD_RENEWALS], total[SD_NO_RENEW], total[SD_ABORT_RS1], total[SD_ABORT_RS2], total[SD_ABORT_RS3],
           total[SD_ABORT_WS], total[SD_ABORT_URGENT], total[SD_LOCK_WAIT], total[SD_CTS_LOWER]);
    fflush(stdout);
}

#if SUNDIAL_VERIFY
void Sundial::dump_verify_log() {
    pthread_mutex_lock(&verify_latch);
    mkdir(SUNDIAL_VERIFY_DIR, 0777);
    char path[256];
    snprintf(path, sizeof(path), "%s/node%u.bin", SUNDIAL_VERIFY_DIR, g_node_id);
    FILE * f = fopen(path, "wb");
    uint64_t words = 0;
    if (f) {
        for (uint64_t i = 0; i < SD_MAX_THREADS; i++) {
            std::vector<uint64_t> * log = verify_log[i];
            if (!log->empty())
                fwrite(log->data(), sizeof(uint64_t), log->size(), f);
            words += log->size();
        }
        fclose(f);
    }
    printf("[sundial-verify] wrote %lu words to %s (%s)\n", words, path, f ? "ok" : "FAILED");
    fflush(stdout);
    pthread_mutex_unlock(&verify_latch);
}
#endif

#endif
