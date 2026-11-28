"""One real model-only JSON probe. Does not start services or submit game actions."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from urllib.request import urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mindustry_agent.llm import OpenAICompatibleLlm


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--url', default='http://127.0.0.1:11435')
    parser.add_argument('--model', default='qwen3:14b')
    args = parser.parse_args()
    llm = OpenAICompatibleLlm(base_url=args.url + '/v1', api_key='ollama', model=args.model,
                             timeout_seconds=120, max_tokens=64, reasoning_effort='none', json_mode=True)
    result = llm.complete_json('Return exactly the JSON object {"ok":true}. No other keys or text.', {'purpose': 'local API connection probe'})
    if result.decision != {'ok': True}:
        raise ValueError(f'Unexpected probe JSON: {result.decision}')
    with urlopen(args.url + '/api/ps', timeout=5) as response:
        loaded = json.load(response)
    print(json.dumps({'model': args.model, 'response': result.decision,
                      'latency_seconds': result.latency_seconds, 'usage': result.usage,
                      'loaded': [{k: m.get(k) for k in ('name', 'size', 'size_vram', 'context_length')}
                                 for m in loaded.get('models', [])]}, indent=2))


if __name__ == '__main__':
    main()
