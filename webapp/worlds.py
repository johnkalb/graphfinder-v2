"""'Which worlds do your links reach?' (My links), from worlds_data.json.gz
(build_worlds_data.py). Descriptive only: which of the network's worlds the
user's own links land in. No comparison with other people."""
import base64
import gzip
import json

import numpy as np

SHOW_LINKS = 5   # the user's own links named per world


class WorldsData:
    def __init__(self, obj):
        self.n_nodes = int(obj["n_nodes"])
        self.first_node = obj["first_node"]
        self.last_node = obj["last_node"]
        self.generated = obj.get("generated")
        self.world = np.frombuffer(base64.b64decode(obj["world"]), dtype=np.int16)
        self.worlds = obj["worlds"]
        if len(self.world) != self.n_nodes:
            raise ValueError("world array length does not match n_nodes")

    @classmethod
    def load(cls, path):
        with gzip.open(path, "rt", encoding="utf-8") as f:
            return cls(json.load(f))

    def matches(self, nodes):
        return (len(nodes) == self.n_nodes and nodes[0] == self.first_node
                and nodes[-1] == self.last_node)


def summarize(data, entries):
    """entries: {vertex id: label of the user's link or place}. Returns the
    worlds those land in, most of the user's links first."""
    by_world = {}
    outside = 0
    for i, label in entries.items():
        w = int(data.world[i]) if 0 <= i < data.n_nodes else -1
        if w < 0:
            outside += 1
            continue
        by_world.setdefault(w, []).append(label)
    rows = []
    for w, labels in sorted(by_world.items(), key=lambda kv: (-len(kv[1]), -data.worlds[kv[0]]["people"])):
        info = data.worlds[w]
        labels = sorted(labels)
        rows.append({"id": info["id"], "people": info["people"], "orgs": info["orgs"],
                     "names": info["names"], "links": len(labels), "via": labels[:SHOW_LINKS]})
    return {"links": len(entries), "outside": outside, "worlds": rows,
            "total_worlds": len(data.worlds), "generated": data.generated}
