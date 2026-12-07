#include "global.h"
#if CC_ALG == ARIA   // compiled for every protocol by the Makefile; empty unless ARIA
#include "row.h"
#include "aria.h"
#include "row_aria.h"

void Row_aria::init(row_t * row) {
    _row = row;
    _rres.store(0);
    _wres.store(0);
    _ver = 0;
}

bool Row_aria::reserve_min(std::atomic<uint64_t> & word, uint64_t key) {
    // Same rule as AriaHelper::reserve_read / reserve_write: a newer epoch overwrites, the same epoch keeps the min.
    uint64_t old_value = word.load();
    for (;;) {
        uint64_t old_epoch = aria_epoch(old_value);
        uint64_t epoch = aria_epoch(key);
        if (old_epoch > epoch)
            return false;
        if (old_epoch == epoch && old_value != 0 && aria_tid(old_value) <= aria_tid(key))
            return true;
        if (word.compare_exchange_weak(old_value, key))
            return true;
    }
}

void Row_aria::reserve(access_t type, uint64_t ts) {
    uint64_t key = aria_key(ts);
    bool ok = reserve_min(_rres, key);
    if (type == WR)
        ok = reserve_min(_wres, key) && ok;
    if (!ok)
        aria_man.count_invariant();
}

uint32_t Row_aria::check(access_t type, uint64_t ts) {
    uint64_t epoch = aria_epoch(ts);
    uint64_t tid = aria_tid(ts);
    uint64_t w = _wres.load();
    uint64_t r = _rres.load();
    bool w_smaller = aria_epoch(w) == epoch && aria_tid(w) < tid;   // a smaller TID writes this tuple
    uint32_t flags = 0;
    // Every access reads the tuple (RD, or the read half of a read-modify-write).
    if (w_smaller)
        flags |= ARIA_RAW;
    if (type == WR) {
        if (w_smaller)
            flags |= ARIA_WAW;
        if (aria_epoch(r) == epoch && aria_tid(r) < tid)
            flags |= ARIA_WAR;
    }
    return flags;
}

void Row_aria::write(row_t * data, uint64_t ts) {
    _row->copy(data);
    _ver = aria_key(ts);
}

#endif // CC_ALG == ARIA
