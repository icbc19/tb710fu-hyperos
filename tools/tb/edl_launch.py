"""Run bkerler/edl with a longer wait for the loader's answer after a data transfer (#82).

Started by sources.EdlSource with edl's own Python interpreter: `<python> edl_launch.py <edl arguments>`.
Standard library plus the edlclient installed next to that interpreter; nothing in edl is changed on disk.

edl's firehose.wait_for_data() gives up after four empty reads (about 4.4 s in all). When the USB path
adds latency, the loader's ACK for a large write can arrive later than that and edl reports `Error:{}`. Here edl stops waiting only
after TB_EDL_ACK_TIMEOUT seconds (default 60) in a row without any data; an answer that arrives quickly is
returned exactly as before. If edlclient does not look as expected, edl runs unchanged.
"""
import math, os, sys, time

DEFAULT_ACK_TIMEOUT = 60.0


def ack_timeout():
    try:
        value = float(os.environ.get('TB_EDL_ACK_TIMEOUT', DEFAULT_ACK_TIMEOUT))
    except ValueError:
        return DEFAULT_ACK_TIMEOUT
    return value if math.isfinite(value) and value > 0 else DEFAULT_ACK_TIMEOUT    # inf / nan would never time out


def make_wait_for_data(limit, clock=time.monotonic, sleep=time.sleep):
    """firehose.wait_for_data with the four-empty-reads limit replaced by `limit` seconds without data."""
    def wait_for_data(self):
        tmp = bytearray()
        last = clock()
        while b'response value' not in tmp:
            res = self.cdc.read(timeout=None)
            if res == b'':
                if clock() - last >= limit:
                    break
                sleep(0.1)
                continue
            last = clock()
            tmp += res
        return tmp
    return wait_for_data


def patch(limit):
    """Install the longer wait; returns a note for the log when edlclient is not as expected (edl then runs as is)."""
    try:
        from edlclient.Library import firehose as fh
    except Exception as e:      # noqa: BLE001 - any import problem: run edl unchanged
        return f'edl_launch: edlclient.Library.firehose not importable ({type(e).__name__}), edl runs unchanged'
    cls = getattr(fh, 'firehose', None)
    if cls is None or not callable(getattr(cls, 'wait_for_data', None)):
        return 'edl_launch: firehose.wait_for_data not present, edl runs unchanged'
    cls.wait_for_data = make_wait_for_data(limit)
    return None


def main():
    note = patch(ack_timeout())
    if note:
        print(note, flush=True)
    from edlclient.edl import run
    sys.argv[0] = 'edl'
    return run()


if __name__ == '__main__':
    sys.exit(main())
