import os
import subprocess
import sys
import tempfile
from pathlib import Path
from scripts.repaint_lock import acquire
from scripts.repaint_queue import project_slot
import scripts.repaint_queue as queue
import cv2

with tempfile.TemporaryDirectory() as tmp:
    queue.ROOT = Path(tmp)
    queue.MAX_ACTIVE_PROJECTS = 1
    with project_slot() as first:
        with project_slot() as second:
            assert first and not second
    with project_slot() as third:
        assert third
    path = Path(tmp) / 'worker.lock'
    child = """from scripts.repaint_lock import acquire
import sys
with open(sys.argv[1], 'a') as lock:
    try: acquire(lock, wait=False)
    except BlockingIOError: sys.exit(3)
"""
    def probe():
        return subprocess.run([sys.executable, '-c', child, str(path)]).returncode
    with path.open('a') as lock:
        acquire(lock)
        assert probe() == 3
    assert probe() == 0
assert cv2.FaceDetectorYN.create('models/yunet.onnx', '', (320, 320))
print('PASS: capacity, lock contention, release, face model')
