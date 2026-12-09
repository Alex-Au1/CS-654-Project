/*
   Copyright 2016 Massachusetts Institute of Technology

   Licensed under the Apache License, Version 2.0 (the "License");
   you may not use this file except in compliance with the License.
   You may obtain a copy of the License at

       http://www.apache.org/licenses/LICENSE-2.0

   Unless required by applicable law or agreed to in writing, software
   distributed under the License is distributed on an "AS IS" BASIS,
   WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
   See the License for the specific language governing permissions and
   limitations under the License.
*/

#include "global.h"
#include "manager.h"
#include "thread.h"
#include "worker_thread.h"
#include "txn.h"
#include "wl.h"
#include "query.h"
#include "ycsb_query.h"
#include "tpcc_query.h"
#include "math.h"
#include "helper.h"
#include "msg_thread.h"
#include "msg_queue.h"
#include "work_queue.h"
#include "logger.h"
#include "message.h"
#include "abort_queue.h"
#include "maat.h"
#include "sundial.h"
#if CC_ALG == ARIA
#include "aria.h"
#endif
#if CC_ALG == BAMBOO || CC_ALG == WOUND_WAIT
#include "bamboo.h"
#endif

void WorkerThread::setup() {

	if( get_thd_id() == 0) {
    send_init_done_to_all_nodes();
  }
  _thd_txn_id = 0;

}

void WorkerThread::process(Message * msg) {
  RC rc __attribute__ ((unused));

  DEBUG("%ld Processing %ld %d\n",get_thd_id(),msg->get_txn_id(),msg->get_rtype());
  assert(msg->get_rtype() == CL_QRY || msg->get_txn_id() != UINT64_MAX);
  uint64_t starttime = get_sys_clock();
		switch(msg->get_rtype()) {
			case RPASS:
        //rc = process_rpass(msg);
				break;
			case RPREPARE: 
        rc = process_rprepare(msg);
				break;
			case RFWD:
        rc = process_rfwd(msg);
				break;
			case RQRY:
        rc = process_rqry(msg);
				break;
			case RQRY_CONT:
        rc = process_rqry_cont(msg);
				break;
			case RQRY_RSP:
        rc = process_rqry_rsp(msg);
				break;
			case RFIN: 
        rc = process_rfin(msg);
				break;
			case RACK_PREP:
        rc = process_rack_prep(msg);
				break;
			case RACK_FIN:
        rc = process_rack_rfin(msg);
				break;
			case RTXN_CONT:
        rc = process_rtxn_cont(msg);
				break;
      case CL_QRY:
			case RTXN:
#if CC_ALG == CALVIN
        rc = process_calvin_rtxn(msg);
#else
        rc = process_rtxn(msg);
#endif
				break;
#if CC_ALG == BAMBOO || CC_ALG == WOUND_WAIT
			case RBB_WAKE:
        rc = process_bb_wake(msg);
				break;
#endif
			case LOG_FLUSHED:
        rc = process_log_flushed(msg);
				break;
			case LOG_MSG:
        rc = process_log_msg(msg);
				break;
			case LOG_MSG_RSP:
        rc = process_log_msg_rsp(msg);
				break;
			default:
        printf("Msg: %d\n",msg->get_rtype());
        fflush(stdout);
				assert(false);
				break;
		}
  uint64_t timespan = get_sys_clock() - starttime;
  INC_STATS(get_thd_id(),worker_process_cnt,1);
  INC_STATS(get_thd_id(),worker_process_time,timespan);
  INC_STATS(get_thd_id(),worker_process_cnt_by_type[msg->rtype],1);
  INC_STATS(get_thd_id(),worker_process_time_by_type[msg->rtype],timespan);
  DEBUG("%ld EndProcessing %d %ld\n",get_thd_id(),msg->get_rtype(),msg->get_txn_id());
}

void WorkerThread::check_if_done(RC rc) {
  if(txn_man->waiting_for_response())
    return;
  if(rc == Commit)
    commit();
  if(rc == Abort)
    abort();
}

void WorkerThread::release_txn_man() {
  txn_table.release_transaction_manager(get_thd_id(),txn_man->get_txn_id(),txn_man->get_batch_id());
  txn_man = NULL;
}

void WorkerThread::calvin_wrapup() {
  txn_man->release_locks(RCOK);
  txn_man->commit_stats();
  DEBUG("(%ld,%ld) calvin ack to %ld\n",txn_man->get_txn_id(),txn_man->get_batch_id(),txn_man->return_id);
  if(txn_man->return_id == g_node_id) {
    work_queue.sequencer_enqueue(_thd_id,Message::create_message(txn_man,CALVIN_ACK));
  } else {
    msg_queue.enqueue(get_thd_id(),Message::create_message(txn_man,CALVIN_ACK),txn_man->return_id);
  }
  release_txn_man();
}

// Can't use txn_man after this function
void WorkerThread::commit() {
  //TxnManager * txn_man = txn_table.get_transaction_manager(txn_id,0);
  //txn_man->release_locks(RCOK);
  //        txn_man->commit_stats();
  assert(txn_man);
  assert(IS_LOCAL(txn_man->get_txn_id()));

  uint64_t timespan = get_sys_clock() - txn_man->txn_stats.starttime;
  DEBUG("COMMIT %ld %f -- %f\n",txn_man->get_txn_id(),simulation->seconds_from_start(get_sys_clock()),(double)timespan/ BILLION);

  // Send result back to client
#if !SERVER_GENERATE_QUERIES
  msg_queue.enqueue(get_thd_id(),Message::create_message(txn_man,CL_RSP),txn_man->client_id);
#endif
  // remove txn from pool
  release_txn_man();
  // Do not use txn_man after this

}

void WorkerThread::abort() {

  DEBUG("ABORT %ld -- %f\n",txn_man->get_txn_id(),(double)get_sys_clock() - run_starttime/ BILLION);
  // TODO: TPCC Rollback here

  ++txn_man->abort_cnt;
#if CC_ALG == ARIA
  // Aria: no back-off; the txn is re-run at the front of the next batch.
  {
    uint64_t ts = txn_man->get_timestamp();
    txn_man->reset();
    aria_man.retry(txn_man->get_txn_id(), ts);
    return;
  }
#endif
  txn_man->reset();

  uint64_t penalty = abort_queue.enqueue(get_thd_id(), txn_man->get_txn_id(),txn_man->get_abort_cnt());

  txn_man->txn_stats.total_abort_time += penalty;

}

TxnManager * WorkerThread::get_transaction_manager(Message * msg) {
#if CC_ALG == CALVIN
  TxnManager * local_txn_man = txn_table.get_transaction_manager(get_thd_id(),msg->get_txn_id(),msg->get_batch_id());
#else
  TxnManager * local_txn_man = txn_table.get_transaction_manager(get_thd_id(),msg->get_txn_id(),0);
#endif
  return local_txn_man;
}

RC WorkerThread::run() {
  tsetup();
  printf("Running WorkerThread %ld\n",_thd_id);

  uint64_t ready_starttime;
  uint64_t idle_starttime = 0;

	while(!simulation->is_done()) {
    txn_man = NULL;
    heartbeat();

    progress_stats();

    Message * msg = work_queue.dequeue(get_thd_id());

    if(!msg) {
      if(idle_starttime ==0)
        idle_starttime = get_sys_clock();
      continue;
    }
    if(idle_starttime > 0) {
      INC_STATS(_thd_id,worker_idle_time,get_sys_clock() - idle_starttime);
      idle_starttime = 0;
    }
    //uint64_t starttime = get_sys_clock();

#if CC_ALG == BAMBOO || CC_ALG == WOUND_WAIT
    // Bamboo messages must not create a TxnManager for a txn that is gone (stale message).
    if(msg->rtype == RWOUND) {
      bb_man.on_rwound(get_thd_id(), msg);
      msg->release();
      continue;
    }
    if(msg->rtype == RBB_WAKE) {
      TxnManager * t = NULL;
      int r = txn_table.bb_acquire(get_thd_id(), msg->get_txn_id(), t);
      if(r == 2) {
        work_queue.enqueue(get_thd_id(),msg,true);
        continue;
      }
      if(r == 0) {
        bb_man.count_thd(get_thd_id(), BB_S_WAKE_STALE);
        msg->release();
        continue;
      }
      txn_man = t;
      txn_man->register_thread(this);
      process(msg);
      if(txn_man) {
        bool ready = txn_man->set_ready();
        assert(ready);
      }
      msg->release();
      continue;
    }
#endif

    if(msg->rtype != CL_QRY || CC_ALG == CALVIN) {
      txn_man = get_transaction_manager(msg);

      if (CC_ALG != CALVIN && IS_LOCAL(txn_man->get_txn_id())) {
        if (msg->rtype != RTXN_CONT && ((msg->rtype != RACK_PREP) || (txn_man->get_rsp_cnt() == 1))) {
          txn_man->txn_stats.work_queue_time_short += msg->lat_work_queue_time;
          txn_man->txn_stats.cc_block_time_short += msg->lat_cc_block_time;
          txn_man->txn_stats.cc_time_short += msg->lat_cc_time;
          txn_man->txn_stats.msg_queue_time_short += msg->lat_msg_queue_time;
          txn_man->txn_stats.process_time_short += msg->lat_process_time;
          /*
          if (msg->lat_network_time/BILLION > 1.0) {
            printf("%ld %d %ld -> %ld: %f %f\n",msg->txn_id, msg->rtype, msg->return_node_id,get_node_id() ,msg->lat_network_time/BILLION, msg->lat_other_time/BILLION);
          } 
          */
          txn_man->txn_stats.network_time_short += msg->lat_network_time;
        }

      } else {
          txn_man->txn_stats.clear_short();
      }
      if (CC_ALG != CALVIN) {
        txn_man->txn_stats.lat_network_time_start = msg->lat_network_time;
        txn_man->txn_stats.lat_other_time_start = msg->lat_other_time;
      }
      txn_man->txn_stats.msg_queue_time += msg->mq_time;
      txn_man->txn_stats.msg_queue_time_short += msg->mq_time;
      msg->mq_time = 0;
      txn_man->txn_stats.work_queue_time += msg->wq_time;
      txn_man->txn_stats.work_queue_time_short += msg->wq_time;
      //txn_man->txn_stats.network_time += msg->ntwk_time;
      msg->wq_time = 0;
      txn_man->txn_stats.work_queue_cnt += 1;


      ready_starttime = get_sys_clock();
      bool ready = txn_man->unset_ready();
      INC_STATS(get_thd_id(),worker_activate_txn_time,get_sys_clock() - ready_starttime);
      if(!ready) {
        // Return to work queue, end processing
        work_queue.enqueue(get_thd_id(),msg,true);
        continue;
      }
      txn_man->register_thread(this);
    }

    process(msg);

    ready_starttime = get_sys_clock();
    if(txn_man) {
      bool ready = txn_man->set_ready();
      assert(ready);
    }
    INC_STATS(get_thd_id(),worker_deactivate_txn_time,get_sys_clock() - ready_starttime);

    // delete message
    ready_starttime = get_sys_clock();
#if CC_ALG != CALVIN
    msg->release();
#endif
    INC_STATS(get_thd_id(),worker_release_msg_time,get_sys_clock() - ready_starttime);

	}
  printf("FINISH %ld:%ld\n",_node_id,_thd_id);
  fflush(stdout);
  return FINISH;
}

RC WorkerThread::process_rfin(Message * msg) {
  DEBUG("RFIN %ld\n",msg->get_txn_id());
  assert(CC_ALG != CALVIN);

  M_ASSERT_V(!IS_LOCAL(msg->get_txn_id()),"RFIN local: %ld %ld/%d\n",msg->get_txn_id(),msg->get_txn_id()%g_node_cnt,g_node_id);
#if CC_ALG == MAAT
  txn_man->set_commit_timestamp(((FinishMessage*)msg)->commit_timestamp);
#endif
#if CC_ALG == SUNDIAL
  if(((FinishMessage*)msg)->rc != Abort)
    sundial_man.set_commit_ts(txn_man,((FinishMessage*)msg)->commit_timestamp);
#endif
#if CC_ALG == BAMBOO || CC_ALG == WOUND_WAIT
  bb_man.unpark(txn_man);      // e.g. an abort while this part waits for its barrier before voting
  txn_man->bb_fin_done = true;
#endif

  if(((FinishMessage*)msg)->rc == Abort) {
    txn_man->abort();
    txn_man->reset();
    txn_man->reset_query();
    msg_queue.enqueue(get_thd_id(),Message::create_message(txn_man,RACK_FIN),GET_NODE_ID(msg->get_txn_id()));
    return Abort;
  } 
  txn_man->commit();
  //if(!txn_man->query->readonly() || CC_ALG == OCC)
  if(!((FinishMessage*)msg)->readonly || CC_ALG == MAAT || CC_ALG == OCC || CC_ALG == SUNDIAL || CC_ALG == ARIA || CC_ALG == BAMBOO || CC_ALG == WOUND_WAIT)
    msg_queue.enqueue(get_thd_id(),Message::create_message(txn_man,RACK_FIN),GET_NODE_ID(msg->get_txn_id()));
  release_txn_man();

  return RCOK;
}

RC WorkerThread::process_rack_prep(Message * msg) {
  DEBUG("RPREP_ACK %ld\n",msg->get_txn_id());

  RC rc = RCOK;

#if CC_ALG == BAMBOO || CC_ALG == WOUND_WAIT
  // Votes of an old attempt, or arriving after an early abort (C4), are dropped before they are counted.
  if(((AckMessage*)msg)->bb_attempt != txn_man->bb_attempt || txn_man->bb_phase != BBP_VOTES)
    return RCOK;
  {
    int left = txn_man->received_response(((AckMessage*)msg)->rc);
    assert(left >= 0);
    if(((AckMessage*)msg)->rc == Abort || bb_man.is_aborted(txn_man))
      return txn_man->bb_abort_votes();
    if(left > 0)
      return WAIT;
    bb_man.unpark(txn_man);
    txn_man->bb_phase = BBP_COMMIT_WAIT;
    return bb_finish_multi();
  }
#endif
  int responses_left = txn_man->received_response(((AckMessage*)msg)->rc);
  assert(responses_left >=0);
#if CC_ALG == ARIA
  txn_man->aria_flags |= ((AckMessage*)msg)->aria_flags;
  if(responses_left > 0)
    return WAIT;
  return aria_decide();
#endif
#if CC_ALG == MAAT
  // Integrate bounds
  uint64_t lower = ((AckMessage*)msg)->lower;
  uint64_t upper = ((AckMessage*)msg)->upper;
  if(lower > time_table.get_lower(get_thd_id(),msg->get_txn_id())) {
    time_table.set_lower(get_thd_id(),msg->get_txn_id(),lower);
  }
  if(upper < time_table.get_upper(get_thd_id(),msg->get_txn_id())) {
    time_table.set_upper(get_thd_id(),msg->get_txn_id(),upper);
  }
  DEBUG("%ld bound set: [%ld,%ld] -> [%ld,%ld]\n",msg->get_txn_id(),lower,upper,time_table.get_lower(get_thd_id(),msg->get_txn_id()),time_table.get_upper(get_thd_id(),msg->get_txn_id()));
  if(((AckMessage*)msg)->rc != RCOK) {
    time_table.set_state(get_thd_id(),msg->get_txn_id(),MAAT_ABORTED);
  }
#endif
  if(responses_left > 0) 
    return WAIT;

  // Done waiting 
  if(txn_man->get_rc() == RCOK) {
    rc  = txn_man->validate();
  }
  if(rc == Abort || txn_man->get_rc() == Abort) {
    txn_man->txn->rc = Abort;
    rc = Abort;
  }
  txn_man->send_finish_messages();
  if(rc == Abort) {
    txn_man->abort();
  } else {
    txn_man->commit();
  }

  return rc;
}

RC WorkerThread::process_rack_rfin(Message * msg) {
  DEBUG("RFIN_ACK %ld\n",msg->get_txn_id());

  RC rc = RCOK;

  int responses_left = txn_man->received_response(((AckMessage*)msg)->rc);
  assert(responses_left >=0);
  if(responses_left > 0) 
    return WAIT;

  // Done waiting 
  txn_man->txn_stats.twopc_time += get_sys_clock() - txn_man->txn_stats.wait_starttime;

  if(txn_man->get_rc() == RCOK) {
    //txn_man->commit();
    commit();
  } else {
    //txn_man->abort();
    abort();
  }
#if CC_ALG == ARIA
  aria_man.finished();
#endif
  return rc;
}

RC WorkerThread::process_rqry_rsp(Message * msg) {
  DEBUG("RQRY_RSP %ld\n",msg->get_txn_id());
  assert(IS_LOCAL(msg->get_txn_id()));

  txn_man->txn_stats.remote_wait_time += get_sys_clock() - txn_man->txn_stats.wait_starttime;

  if(((QueryResponseMessage*)msg)->rc == Abort) {
    txn_man->start_abort();
    return Abort;
  }
#if CC_ALG == SUNDIAL
  if(((QueryResponseMessage*)msg)->sd_min_cts > txn_man->commit_timestamp)
    txn_man->commit_timestamp = ((QueryResponseMessage*)msg)->sd_min_cts;
#endif

  RC rc = txn_man->run_txn();
  check_if_done(rc);
  return rc;

}

RC WorkerThread::process_rqry(Message * msg) {
  DEBUG("RQRY %ld\n",msg->get_txn_id());
  M_ASSERT_V(!IS_LOCAL(msg->get_txn_id()),"RQRY local: %ld %ld/%d\n",msg->get_txn_id(),msg->get_txn_id()%g_node_cnt,g_node_id);
  assert(!IS_LOCAL(msg->get_txn_id()));
  RC rc = RCOK;

  msg->copy_to_txn(txn_man);

#if CC_ALG == MVCC
  txn_table.update_min_ts(get_thd_id(),txn_man->get_txn_id(),0,txn_man->get_timestamp());
#endif
#if CC_ALG == MAAT
          time_table.init(get_thd_id(),txn_man->get_txn_id());
#endif
#if CC_ALG == BAMBOO || CC_ALG == WOUND_WAIT
  if(!txn_man->bb_valid || txn_man->bb_attempt != txn_man->bb_rqry_attempt)
    bb_man.begin(txn_man, txn_man->bb_rqry_attempt);
#endif

  rc = txn_man->run_txn();

  // Send response
  if(rc != WAIT) {
    msg_queue.enqueue(get_thd_id(),Message::create_message(txn_man,RQRY_RSP),txn_man->return_id);
  }
  return rc;
}

RC WorkerThread::process_rqry_cont(Message * msg) {
  DEBUG("RQRY_CONT %ld\n",msg->get_txn_id());
  assert(!IS_LOCAL(msg->get_txn_id()));
  RC rc = RCOK;

  txn_man->run_txn_post_wait();
  rc = txn_man->run_txn();

  // Send response
  if(rc != WAIT) {
    msg_queue.enqueue(get_thd_id(),Message::create_message(txn_man,RQRY_RSP),txn_man->return_id);
  }
  return rc;
}


RC WorkerThread::process_rtxn_cont(Message * msg) {
  DEBUG("RTXN_CONT %ld\n",msg->get_txn_id());
  assert(IS_LOCAL(msg->get_txn_id()));
#if CC_ALG == ARIA
  // Aria never waits during execution: RTXN_CONT is the batch loop starting this txn's commit phase.
  return process_aria_commit(msg);
#endif

  txn_man->txn_stats.local_wait_time += get_sys_clock() - txn_man->txn_stats.wait_starttime;

  txn_man->run_txn_post_wait();
  RC rc = txn_man->run_txn();
  check_if_done(rc);
  return RCOK;
}

RC WorkerThread::process_rprepare(Message * msg) {
  DEBUG("RPREP %ld\n",msg->get_txn_id());
    RC rc = RCOK;

#if CC_ALG == SUNDIAL
    sundial_man.set_commit_ts(txn_man,((PrepareMessage*)msg)->sd_commit_ts);
#endif
#if CC_ALG == BAMBOO || CC_ALG == WOUND_WAIT
    if(((PrepareMessage*)msg)->bb_attempt != txn_man->bb_attempt || txn_man->bb_fin_done)
      return RCOK;
    return txn_man->bb_prepare();
#endif
    // Validate transaction
    rc  = txn_man->validate();
    txn_man->set_rc(rc);
    msg_queue.enqueue(get_thd_id(),Message::create_message(txn_man,RACK_PREP),msg->return_node_id);
    // Clean up as soon as abort is possible
    if(rc == Abort) {
      txn_man->abort();
    }

    return rc;
}

uint64_t WorkerThread::get_next_txn_id() {
  uint64_t txn_id = ( get_node_id() + get_thd_id() * g_node_cnt) 
							+ (g_thread_cnt * g_node_cnt * _thd_txn_id);
  ++_thd_txn_id;
  return txn_id;
}

RC WorkerThread::process_rtxn(Message * msg) {
        RC rc = RCOK;
        uint64_t txn_id = UINT64_MAX;

        if(msg->get_rtype() == CL_QRY) {
          // This is a new transaction

					// Only set new txn_id when txn first starts
          txn_id = get_next_txn_id();
          msg->txn_id = txn_id;

					// Put txn in txn_table
          txn_man = txn_table.get_transaction_manager(get_thd_id(),txn_id,0);
          txn_man->register_thread(this);
          uint64_t ready_starttime = get_sys_clock();
          bool ready = txn_man->unset_ready();
          INC_STATS(get_thd_id(),worker_activate_txn_time,get_sys_clock() - ready_starttime);
          assert(ready);
					if (CC_ALG == WAIT_DIE || CC_ALG == BAMBOO || CC_ALG == WOUND_WAIT) {
            txn_man->set_timestamp(get_next_ts());
          }
          txn_man->txn_stats.starttime = get_sys_clock();
          txn_man->txn_stats.restart_starttime = txn_man->txn_stats.starttime;
          msg->copy_to_txn(txn_man);
          DEBUG("START %ld %f %lu\n",txn_man->get_txn_id(),simulation->seconds_from_start(get_sys_clock()),txn_man->txn_stats.starttime);
          INC_STATS(get_thd_id(),local_txn_start_cnt,1);

        } else {
            txn_man->txn_stats.restart_starttime = get_sys_clock();
          DEBUG("RESTART %ld %f %lu\n",txn_man->get_txn_id(),simulation->seconds_from_start(get_sys_clock()),txn_man->txn_stats.starttime);
        }

#if CC_ALG == ARIA
          // Aria: the batch loop put this txn's TID for the current batch in batch_id.
          txn_man->set_timestamp(aria_man.stamp(msg->batch_id,txn_man->query->readonly()));
#endif
          // Get new timestamps
          if(is_cc_new_timestamp()) {
            txn_man->set_timestamp(get_next_ts());
					}
#if CC_ALG == MVCC
          txn_table.update_min_ts(get_thd_id(),txn_id,0,txn_man->get_timestamp());
#endif

#if CC_ALG == OCC
          txn_man->set_start_timestamp(get_next_ts());
#endif
#if CC_ALG == SUNDIAL
          txn_man->commit_timestamp = sundial_man.start_cts(get_thd_id());
#endif
#if CC_ALG == BAMBOO || CC_ALG == WOUND_WAIT
          // new timestamp per attempt (is_cc_new_timestamp, replaces the static C2 timestamp); new attempt number (C3)
          bb_man.begin(txn_man, msg->get_rtype() == CL_QRY ? 0 : txn_man->bb_attempt + 1);
#endif
#if CC_ALG == MAAT
          time_table.init(get_thd_id(),txn_man->get_txn_id());
          assert(time_table.get_lower(get_thd_id(),txn_man->get_txn_id()) == 0);
          assert(time_table.get_upper(get_thd_id(),txn_man->get_txn_id()) == UINT64_MAX);
          assert(time_table.get_state(get_thd_id(),txn_man->get_txn_id()) == MAAT_RUNNING);
#endif

    rc = init_phase();
    if(rc != RCOK)
      return rc;

    // Execute transaction
    rc = txn_man->run_txn();
  check_if_done(rc);
    return rc;
}

RC WorkerThread::init_phase() {
  RC rc = RCOK;
  //m_query->part_touched[m_query->part_touched_cnt++] = m_query->part_to_access[0];
  return rc;
}


RC WorkerThread::process_log_msg(Message * msg) {
  assert(ISREPLICA);
  DEBUG("REPLICA PROCESS %ld\n",msg->get_txn_id());
  LogRecord * record = logger.createRecord(&((LogMessage*)msg)->record);
  logger.enqueueRecord(record);
  return RCOK;
}

RC WorkerThread::process_log_msg_rsp(Message * msg) {
  DEBUG("REPLICA RSP %ld\n",msg->get_txn_id());
  txn_man->repl_finished = true;
  if(txn_man->log_flushed)
    commit();
  return RCOK;
}

RC WorkerThread::process_log_flushed(Message * msg) {
  DEBUG("LOG FLUSHED %ld\n",msg->get_txn_id());
  if(ISREPLICA) {
    msg_queue.enqueue(get_thd_id(),Message::create_message(msg->txn_id,LOG_MSG_RSP),GET_NODE_ID(msg->txn_id)); 
    return RCOK;
  }

  txn_man->log_flushed = true;
  if(g_repl_cnt == 0 || txn_man->repl_finished)
    commit();
  return RCOK; 
}

RC WorkerThread::process_rfwd(Message * msg) {
  DEBUG("RFWD (%ld,%ld)\n",msg->get_txn_id(),msg->get_batch_id());
  txn_man->txn_stats.remote_wait_time += get_sys_clock() - txn_man->txn_stats.wait_starttime;
  assert(CC_ALG == CALVIN);
  int responses_left = txn_man->received_response(((ForwardMessage*)msg)->rc);
  assert(responses_left >=0);
  if(txn_man->calvin_collect_phase_done()) {
    assert(ISSERVERN(txn_man->return_id));
    RC rc = txn_man->run_calvin_txn();
    if(rc == RCOK && txn_man->calvin_exec_phase_done()) {
      calvin_wrapup();
      return RCOK;
    }   
  }
  return WAIT;

}

RC WorkerThread::process_calvin_rtxn(Message * msg) {

  DEBUG("START %ld %f %lu\n",txn_man->get_txn_id(),simulation->seconds_from_start(get_sys_clock()),txn_man->txn_stats.starttime);
  assert(ISSERVERN(txn_man->return_id));
  txn_man->txn_stats.local_wait_time += get_sys_clock() - txn_man->txn_stats.wait_starttime;
  // Execute
  RC rc = txn_man->run_calvin_txn();
  //if((txn_man->phase==6 && rc == RCOK) || txn_man->active_cnt == 0 || txn_man->participant_cnt == 1) {
  if(rc == RCOK && txn_man->calvin_exec_phase_done()) {
    calvin_wrapup();
  }
  return RCOK;

}


#if CC_ALG == ARIA
// Commit phase of one batch txn on its home node: check the local accesses, then ask every participant for its
// flags (RPREPARE -> RACK_PREP) unless the txn is read-only.
RC WorkerThread::process_aria_commit(Message * msg) {
  txn_man->txn_stats.wait_starttime = get_sys_clock();
  txn_man->aria_flags = 0;
  txn_man->validate();   // aria_flags = this node's flags
  if(txn_man->is_multi_part() && !aria_ro(txn_man->get_timestamp())) {
    txn_man->send_prepare_messages();
    return WAIT_REM;
  }
  return aria_decide();
}

// All flags are in: apply Aria's commit rule, tell the participants (RFIN; they install or drop their writes and
// answer RACK_FIN), and install or drop the local writes. Single-partition txns finish here.
RC WorkerThread::aria_decide() {
  bool ok = aria_man.decide(txn_man);
  txn_man->set_rc(ok ? RCOK : Abort);
  bool multi = txn_man->is_multi_part();
  if(multi)
    txn_man->send_finish_messages();
  if(ok)
    txn_man->commit();
  else
    txn_man->abort();
  if(multi)
    return WAIT_REM;   // process_rack_rfin finishes it
  if(ok)
    commit();
  else
    abort();
  aria_man.finished();
  return ok ? Commit : Abort;
}
#endif

bool WorkerThread::is_cc_new_timestamp() {
  // BAMBOO / WOUND_WAIT: a fresh (young) timestamp on every attempt, as in Bamboo-Public (thread.cpp: Bamboo resets
  // its ts each attempt, WOUND_WAIT draws a new one with WW_STARV_FREE=false "if compared w/ bamboo"). Remote parts
  // get it from the next RQRY (QueryMessage::copy_to_txn); the old attempt's locks are released before the restart.
  return (CC_ALG == MVCC || CC_ALG == TIMESTAMP || CC_ALG == SUNDIAL || CC_ALG == BAMBOO || CC_ALG == WOUND_WAIT);
}

ts_t WorkerThread::get_next_ts() {
	if (g_ts_batch_alloc) {
		if (_curr_ts % g_ts_batch_num == 0) {
			_curr_ts = glob_manager.get_ts(get_thd_id());
			_curr_ts ++;
		} else {
			_curr_ts ++;
		}
		return _curr_ts - 1;
	} else {
		_curr_ts = glob_manager.get_ts(get_thd_id());
		return _curr_ts;
	}
}



#if CC_ALG == BAMBOO || CC_ALG == WOUND_WAIT
// Coordinator of a multi-partition txn after all yes votes: wait for its own commit barrier, then decide.
RC WorkerThread::bb_finish_multi() {
  RC rc = txn_man->bb_commit_local();
  if(rc == WAIT)
    return WAIT;
  txn_man->bb_phase = BBP_FIN;
  txn_man->set_rc(rc == RCOK ? RCOK : Abort);
  txn_man->send_finish_messages();
  if(rc == RCOK) {
    txn_man->commit();
    return RCOK;
  }
  txn_man->abort();
  return Abort;
}

// A parked txn part was made runnable (lock granted / wounded / barrier cleared). Exclusive access.
RC WorkerThread::process_bb_wake(Message * msg) {
  if(((BambooMessage*)msg)->attempt != txn_man->bb_attempt || !txn_man->bb_valid || !bb_man.take_wake(txn_man)) {
    bb_man.count_thd(get_thd_id(), BB_S_WAKE_STALE);
    return RCOK;
  }
  bool local = IS_LOCAL(txn_man->get_txn_id());
  RC rc = RCOK;
  switch(txn_man->bb_wait_kind) {
    case BBW_LOCK:
      if(!bb_man.is_aborted(txn_man) && !bb_man.wait_granted(txn_man)) {
        // spurious: re-park and re-check (a grant / wound may have raced with re-parking)
        bb_man.park(txn_man, BBW_LOCK);
        if((bb_man.is_aborted(txn_man) || bb_man.wait_granted(txn_man)))
          bb_man.wake(txn_man, get_thd_id());
        return WAIT;
      }
      if(local) {
        txn_man->txn_stats.local_wait_time += get_sys_clock() - txn_man->txn_stats.wait_starttime;
        rc = txn_man->run_txn_post_wait();
        rc = txn_man->run_txn();
        check_if_done(rc);
      } else {
        txn_man->run_txn_post_wait();
        rc = txn_man->run_txn();
        if(rc != WAIT)
          msg_queue.enqueue(get_thd_id(),Message::create_message(txn_man,RQRY_RSP),txn_man->return_id);
      }
      return rc;
    case BBW_PREPARE:
      if(txn_man->bb_fin_done)
        return RCOK;
      return txn_man->bb_prepare();
    case BBW_COMMIT:
      if(txn_man->is_multi_part())
        return bb_finish_multi();
      rc = txn_man->bb_commit_local();
      if(rc == RCOK) {
        rc = txn_man->commit();
        check_if_done(rc);
      } else if(rc == Abort) {
        rc = txn_man->start_abort();
        check_if_done(rc);
      }
      return rc;
    case BBW_VOTES:
      if(bb_man.is_aborted(txn_man))
        return txn_man->bb_abort_votes();
      bb_man.park(txn_man, BBW_VOTES);
      if(bb_man.is_aborted(txn_man))
        bb_man.wake(txn_man, get_thd_id());
      return WAIT_REM;
    default:
      bb_man.count_thd(get_thd_id(), BB_S_WAKE_STALE);
      return RCOK;
  }
}
#endif
