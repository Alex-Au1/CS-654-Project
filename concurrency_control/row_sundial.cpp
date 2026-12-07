#include "global.h"
#include "helper.h"
#include "row.h"
#include "txn.h"
#include "txn_table.h"
#include "mem_alloc.h"
#include "row_sundial.h"
#include "sundial.h"

#if CC_ALG == SUNDIAL

void Row_sundial::init(row_t * row) {
    _row = row;
    latch = new pthread_mutex_t;
    pthread_mutex_init(latch, NULL);
    _wts = 0;
    _rts = 0;
    _owner = NULL;
    _num_waiters = 0;
    for (uint32_t i = 0; i < SUNDIAL_MAX_WAITS; i++)
        _waiters[i] = NULL;
}

RC Row_sundial::access(access_t type, TxnManager * txn, row_t * local) {
    uint64_t starttime = get_sys_clock();
    RC rc = RCOK;
    pthread_mutex_lock(latch);
    if (type == WR) {
        if (_owner == NULL) {
            _owner = txn;
        } else if (_owner != txn) {
            // Wait-die (Sundial Row_tictoc::write): an older txn (smaller timestamp = higher priority) waits for a
            // younger owner if the wait set is not full; otherwise the requester dies.
            assert(txn->get_timestamp() != _owner->get_timestamp());
            if (_num_waiters < SUNDIAL_MAX_WAITS && txn->get_timestamp() < _owner->get_timestamp()) {
                uint32_t pos = _num_waiters;
                while (pos > 0 && _waiters[pos - 1]->get_timestamp() > txn->get_timestamp()) {
                    _waiters[pos] = _waiters[pos - 1];
                    pos--;
                }
                _waiters[pos] = txn;
                _num_waiters++;
                ATOM_CAS(txn->lock_ready, 1, 0);
                txn->incr_lr();
                txn->twopl_wait_start = get_sys_clock();
                sundial_man.count(txn, SD_LOCK_WAIT);
                rc = WAIT;
            } else {
                sundial_man.count(txn, SD_ABORT_WS);
                rc = Abort;
            }
        }
    }
    if (rc == RCOK) {
        txn->sd_wts = _wts;
        txn->sd_rts = _rts;
        local->copy(_row);
    }
    pthread_mutex_unlock(latch);
    uint64_t timespan = get_sys_clock() - starttime;
    txn->txn_stats.cc_time += timespan;
    txn->txn_stats.cc_time_short += timespan;
    return rc;
}

void Row_sundial::post_wait(TxnManager * txn, row_t * local) {
    pthread_mutex_lock(latch);
    assert(_owner == txn);
    txn->sd_wts = _wts;
    txn->sd_rts = _rts;
    local->copy(_row);
    pthread_mutex_unlock(latch);
}

// Sundial Row_tictoc::try_renew (non-ATOMIC_WORD, no TRACK_LAST), including its abort-cause counters:
//   rs1: the tuple has a newer version (and it is not the one right after commit_ts)
//   rs2: the newer version's wts == commit_ts + 1
//   rs3: the tuple is locked by a writer
bool Row_sundial::try_renew(TxnManager * txn, uint64_t wts, uint64_t commit_ts) {
    if (wts != _wts) {
        sundial_man.count(txn, (_wts == commit_ts + 1) ? SD_ABORT_RS2 : SD_ABORT_RS1);
        return false;
    }
    pthread_mutex_lock(latch);
    // Deviation: a lock held by this same txn (it read, then wrote the tuple) does not block its own renewal.
    // Sundial merges such accesses into one, so the case never reaches try_renew there.
    if (_owner != NULL && _owner != txn) {
        sundial_man.count(txn, SD_ABORT_RS3);
        pthread_mutex_unlock(latch);
        return false;
    }
    if (wts != _wts) {
        sundial_man.count(txn, (_wts == commit_ts + 1) ? SD_ABORT_RS2 : SD_ABORT_RS1);
        pthread_mutex_unlock(latch);
        return false;
    }
    if (commit_ts > _rts)
        _rts = commit_ts;
    pthread_mutex_unlock(latch);
    return true;
}

void Row_sundial::commit_write(TxnManager * txn, row_t * data, uint64_t commit_ts) {
    pthread_mutex_lock(latch);
    assert(_owner == txn);
    // While we hold the lock nobody can extend rts (try_renew fails on locked tuples), so commit_ts > rts.
    M_ASSERT_V(commit_ts > _rts, "sundial: commit_ts %lu <= rts %lu (wts %lu)\n", commit_ts, _rts, _wts);
    _wts = commit_ts;
    _rts = commit_ts;
    _row->copy(data);
    grant_next(txn);
    pthread_mutex_unlock(latch);
}

void Row_sundial::release(TxnManager * txn) {
    pthread_mutex_lock(latch);
    if (_owner == txn) {
        grant_next(txn);
    } else {
        // Not the owner: drop it from the wait set if present (Sundial: _waiting_set.erase(txn)).
        for (uint32_t i = 0; i < _num_waiters; i++) {
            if (_waiters[i] == txn) {
                for (uint32_t j = i; j + 1 < _num_waiters; j++)
                    _waiters[j] = _waiters[j + 1];
                _num_waiters--;
                _waiters[_num_waiters] = NULL;
                break;
            }
        }
    }
    pthread_mutex_unlock(latch);
}

// Hand the lock to the waiter with the largest timestamp (Sundial: *_waiting_set.rbegin()). Every remaining waiter
// is older than it, so wait-die's invariant (waiters are older than the owner) still holds.
void Row_sundial::grant_next(TxnManager * releaser) {
    if (_num_waiters == 0) {
        _owner = NULL;
        return;
    }
    TxnManager * next = _waiters[_num_waiters - 1];
    _num_waiters--;
    _waiters[_num_waiters] = NULL;
    _owner = next;

    uint64_t timespan = get_sys_clock() - next->twopl_wait_start;
    next->twopl_wait_start = 0;
    next->txn_stats.cc_block_time += timespan;
    next->txn_stats.cc_block_time_short += timespan;
    if (next->decr_lr() == 0) {
        if (ATOM_CAS(next->lock_ready, false, true))
            txn_table.restart_txn(releaser->get_thd_id(), next->get_txn_id(), next->get_batch_id());
    }
}

#endif
