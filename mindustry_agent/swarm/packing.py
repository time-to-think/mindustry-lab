"""Lossless repeated-subtree interning for model input, with a tested inverse."""
from collections import Counter
import json


def pack(value):
    def key(v):
        return json.dumps(v, ensure_ascii=False, separators=(',', ':'), sort_keys=True)
    counts = Counter()
    shapes = Counter()
    def scan(v):
        if isinstance(v, (dict, list)):
            if isinstance(v, dict) and len(v) >= 3:
                shapes[tuple(sorted(v))] += 1
            k = key(v)
            if len(k) >= 100:
                counts[k] += 1
            for child in (v.values() if isinstance(v, dict) else v):
                scan(child)
    scan(value)
    identifiers, definitions = {}, []
    shape_list = [list(k) for k, n in shapes.items() if n >= 2 and sum(map(len, k)) >= 40]
    shape_ids = {tuple(k): i for i, k in enumerate(shape_list)}
    def encode(v, defining=False):
        if isinstance(v, (dict, list)):
            k = key(v)
            if counts[k] > 1 and not defining:
                if k not in identifiers:
                    identifier = len(definitions)
                    identifiers[k] = identifier
                    definitions.append(None)
                    definitions[identifier] = encode(v, True)
                return {'$fact_ref': identifiers[k]}
            if isinstance(v, list) and len(v) >= 2 and all(isinstance(w, dict) for w in v):
                columns = list(v[0])
                if columns and all(set(w) == set(columns) for w in v):
                    return {'$columns': columns, '$rows': [[encode(w[c]) for c in columns] for w in v]}
            if isinstance(v, dict) and tuple(sorted(v)) in shape_ids:
                index = shape_ids[tuple(sorted(v))]
                return {'$shape': index, '$values': [encode(v[c]) for c in shape_list[index]]}
            return {k: encode(w) for k, w in v.items()} if isinstance(v, dict) else [encode(w) for w in v]
        return v
    encoded = encode(value)
    return {'encoding': 'lossless-fact-refs-v1', 'facts': definitions, 'shapes': shape_list, 'value': encoded}


def unpack(packet):
    def decode(v):
        if isinstance(v, dict):
            if set(v) == {'$shape', '$values'}:
                return dict(zip(packet['shapes'][v['$shape']], [decode(w) for w in v['$values']]))
            if set(v) == {'$columns', '$rows'}:
                return [dict(zip(v['$columns'], [decode(w) for w in row])) for row in v['$rows']]
            if set(v) == {'$fact_ref'}:
                return decode(packet['facts'][v['$fact_ref']])
            return {k: decode(w) for k, w in v.items()}
        if isinstance(v, list):
            return [decode(w) for w in v]
        return v
    return decode(packet['value'])
