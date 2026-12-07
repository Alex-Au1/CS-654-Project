#ifndef ROW_ARIA_H
#define ROW_ARIA_H

#include "global.h"
#include <atomic>

class row_t;

class Row_aria {
public:
    void init(row_t * row);

    // Execution phase: reserve the tuple for txn stamp ts. Every access (RD or WR) reserves the read side
    // (Aria's search_for_update puts the key in the read set too); WR also reserves the write side.
    void reserve(access_t type, uint64_t ts);
    // Commit phase: ARIA_RAW / ARIA_WAR / ARIA_WAW flags of this access against the batch's reservations.
    uint32_t check(access_t type, uint64_t ts);
    // Commit phase: install a committed write of the txn with stamp ts.
    void write(row_t * data, uint64_t ts);
    // Stamp (epoch | tid) of the txn that wrote the current version (0 = loaded value). Only used by ARIA_VERIFY.
    uint64_t version() { return _ver; }

private:
    // Returns false if a newer epoch's reservation was found (must never happen: the barriers forbid it).
    static bool reserve_min(std::atomic<uint64_t> & word, uint64_t key);
    row_t * _row;
    std::atomic<uint64_t> _rres;
    std::atomic<uint64_t> _wres;
    uint64_t _ver;
};

#endif
