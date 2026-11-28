import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from scripts import swarm_ollama


class ProjectServiceTest(unittest.TestCase):
    def test_stop_refuses_to_signal_reused_or_unrelated_pid(self):
        with TemporaryDirectory() as directory:
            runtime = Path(directory)
            metadata = {'pid': os.getpid(), 'process_start_ticks': 'not-this-process'}
            (runtime / 'server.json').write_text(json.dumps(metadata))
            with patch.object(swarm_ollama, 'RUNTIME', runtime), patch.object(swarm_ollama.os, 'kill') as kill:
                with self.assertRaises(ValueError):
                    swarm_ollama.stop()
                kill.assert_not_called()

    def test_start_refuses_busy_gpu_without_launching_process(self):
        with TemporaryDirectory() as directory:
            runtime = Path(directory)
            (runtime / 'bin').mkdir()
            (runtime / 'bin' / 'ollama').touch()
            with patch.object(swarm_ollama, 'RUNTIME', runtime), \
                 patch.object(swarm_ollama.subprocess, 'run', return_value=Mock(stdout='0, GPU-test, 4096, 40\n')), \
                 patch.object(swarm_ollama.subprocess, 'Popen') as launch:
                with self.assertRaises(ValueError):
                    swarm_ollama.start(0, 11435, 32768, 1)
                launch.assert_not_called()


if __name__ == '__main__':
    unittest.main()
