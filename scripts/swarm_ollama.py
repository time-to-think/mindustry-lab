"""Start/inspect an isolated project Ollama process; never edits system services."""
from __future__ import annotations

import argparse
import csv
import json
import os
from pathlib import Path
import socket
import signal
import subprocess
import time
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / '.local' / 'ollama'


def inspect(host: str) -> dict:
    status = {}
    for endpoint in ('version', 'tags', 'ps'):
        with urlopen(f'http://{host}/api/{endpoint}', timeout=5) as response:
            status[endpoint] = json.load(response)
    return status


def start(gpu: int, port: int, context: int, parallel: int) -> dict:
    binary = RUNTIME / 'bin' / 'ollama'
    if not binary.is_file():
        raise ValueError(f'Install the official Linux archive under {RUNTIME} first')
    pidfile = RUNTIME / 'server.json'
    if pidfile.exists():
        previous = json.loads(pidfile.read_text())
        try:
            os.kill(previous['pid'], 0)
        except ProcessLookupError:
            pass
        else:
            raise ValueError('Recorded project server is still running; inspect it instead of starting another')
    result = subprocess.run(
        ['nvidia-smi', '--query-gpu=index,uuid,memory.used,utilization.gpu',
         '--format=csv,noheader,nounits'], check=True, capture_output=True, text=True)
    rows = list(csv.reader(result.stdout.splitlines()))
    selected = next((row for row in rows if int(row[0]) == gpu), None)
    if selected is None or int(selected[2]) > 1024 or int(selected[3]) > 5:
        raise ValueError('Requested GPU is not currently idle; do not interfere with its workload')
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', port))
    environment = dict(os.environ)
    environment.update(
        CUDA_VISIBLE_DEVICES=selected[1].strip(), OLLAMA_HOST=f'127.0.0.1:{port}',
        OLLAMA_MODELS=str(RUNTIME / 'models'), OLLAMA_CONTEXT_LENGTH=str(context),
        OLLAMA_NUM_PARALLEL=str(parallel), OLLAMA_MAX_LOADED_MODELS='1',
        OLLAMA_KEEP_ALIVE='60s', OLLAMA_NO_CLOUD='1',
        OLLAMA_VULKAN='false', OLLAMA_SCHED_SPREAD='false',
    )
    log = ROOT / 'runs' / 'ollama-server.log'
    log.parent.mkdir(exist_ok=True)
    with log.open('ab') as output:
        process = subprocess.Popen([str(binary), 'serve'], cwd=ROOT, env=environment,
                                   stdout=output, stderr=subprocess.STDOUT, start_new_session=True)
    metadata = {'pid': process.pid, 'host': environment['OLLAMA_HOST'], 'gpu_index': gpu,
                'gpu_uuid': selected[1].strip(), 'context_length': context, 'parallel': parallel,
                'models': environment['OLLAMA_MODELS'], 'log': str(log), 'started_at': time.time(),
                'process_start_ticks': Path(f'/proc/{process.pid}/stat').read_text().split()[21]}
    pidfile.write_text(json.dumps(metadata, indent=2))
    for _ in range(30):
        if process.poll() is not None:
            raise RuntimeError(f'Project Ollama exited with {process.returncode}; inspect {log}')
        try:
            inspect(metadata['host'])
            return metadata
        except OSError:
            time.sleep(0.25)
    raise RuntimeError(f'Project Ollama readiness timed out; inspect {log} and {pidfile}')


def stop() -> dict:
    metadata = json.loads((RUNTIME / 'server.json').read_text())
    process = Path(f'/proc/{metadata["pid"]}')
    if not process.exists():
        return {'stopped': True, 'already_exited': True}
    command = (process / 'cmdline').read_bytes().split(b'\0')
    if (process.stat().st_uid != os.getuid()
            or command[:2] != [str(RUNTIME / 'bin' / 'ollama').encode(), b'serve']
            or (process / 'stat').read_text().split()[21] != metadata['process_start_ticks']):
        raise ValueError('Recorded PID no longer identifies this project server; refusing to signal it')
    os.kill(metadata['pid'], signal.SIGTERM)
    return {'stop_requested': True, 'pid': metadata['pid']}


def pull(host: str, model: str) -> dict:
    request = Request(f'http://{host}/api/pull',
                      data=json.dumps({'model': model, 'stream': True}).encode(),
                      headers={'Content-Type': 'application/json'})
    last = 0
    final = {}
    with urlopen(request, timeout=120) as response:
        for line in response:
            row = json.loads(line)
            if row.get('error'):
                raise RuntimeError(row['error'])
            if time.monotonic() - last > 15 or row.get('status') == 'success':
                print(json.dumps({k: row[k] for k in ('status', 'completed', 'total') if k in row}), flush=True)
                last = time.monotonic()
            final = row
    if final.get('status') != 'success':
        raise RuntimeError('Model pull ended without success')
    return {'pulled': model, 'host': host}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('start', 'status', 'stop', 'pull'))
    parser.add_argument('--model', default='qwen3:14b')
    parser.add_argument('--gpu', type=int, default=0)
    parser.add_argument('--port', type=int, default=11435)
    parser.add_argument('--context', type=int, default=32768)
    parser.add_argument('--parallel', type=int, default=1, choices=(1, 2))
    args = parser.parse_args()
    if not 1024 <= args.port <= 65535 or not 4096 <= args.context <= 65536:
        parser.error('Use a nonprivileged port and context in 4096..65536')
    if args.action == 'start':
        result = start(args.gpu, args.port, args.context, args.parallel)
    elif args.action == 'stop':
        result = stop()
    elif args.action == 'pull':
        result = pull(f'127.0.0.1:{args.port}', args.model)
    else:
        result = inspect(f'127.0.0.1:{args.port}')
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
