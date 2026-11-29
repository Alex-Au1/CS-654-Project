import time

from .Shell import ShellTools


# ClockWatchTools: checks for wall-clock steps on the machine running the cluster
class ClockWatchTools:
    # watchClockSteps: detect CLOCK_REALTIME steps (e.g. VM time sync). Samples (REALTIME - MONOTONIC) every 100 ms
    # and reports changes larger than threshMs. Backward steps break unsigned wall-clock interval arithmetic,
    # which caused Deneva's CALVIN sequencer runaway on the local WSL2 VM.
    @staticmethod
    def watchClockSteps(durationS: float = 1800, threshMs: float = 0.2) -> int:
        def offset() -> int:
            return time.clock_gettime_ns(time.CLOCK_REALTIME) - time.clock_gettime_ns(time.CLOCK_MONOTONIC)
        prev = offset()
        end = time.monotonic() + durationS
        steps = 0
        while time.monotonic() < end:
            time.sleep(0.1)
            cur = offset()
            d = (cur - prev) / 1e6
            if abs(d) > threshMs:
                steps += 1
                ShellTools.log(f"{time.strftime('%H:%M:%S')} step {d:+.3f} ms ({'BACKWARD' if d < 0 else 'forward'})")
            prev = cur
        ShellTools.log(f"done: {steps} steps > {threshMs} ms in {durationS:.0f} s")
        return steps
