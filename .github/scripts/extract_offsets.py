#!/usr/bin/env python3
"""
Extract ILYASS offsets from Il2CppDumper dump.cs
Usage:
    extract_offsets.py <dump.cs> <output.json>
    extract_offsets.py <dump.cs> <script.json> <output.json>
"""
import re
import json
import sys
from pathlib import Path

# --- Methods sought by class ---
WANTED_CLASS_METHODS = {
    "Transform": ["get_position", "set_position", "set_rotation", "get_rotation"],
    "Component": ["get_transform", "get_gameObject"],
    "Camera":    ["get_main", "WorldToViewportPoint"],
}

# --- Methods sought by name (any class) ---
WANTED_BY_NAME = ["GetLocalPlayer", "GetHead", "IsVisible"]

# --- Tokens that indicate non-gameplay classes ---
HUD_SKIP_TOKENS = (
    "Hud", "HUD", "MiniMap", "Football", "Lobby", "UIHud",
    "UIManager", "UIMenu", "Panel", "Overlay", "MenuController",
)

# --- Field-name hints ---
FIELD_HINTS = {
    "localPlayer":  ["localPlayer", "localplayer", "local_player",
                     "myPlayer", "my_player", "LocalPlayer"],
    "currentMatch": ["currentMatch", "current_match", "curMatch",
                     "cur_match", "CurMatch", "CurrentMatch"],
    "entityList":   ["entityList", "entity_list", "playerList",
                     "player_list", "allPlayers", "all_players",
                     "EntityList", "PlayerList"],
    "staticClass":  ["staticClass", "static_class", "Instance",
                     "instance", "Singleton", "singleton",
                     "Current", "current"],
}

# --- Regexes ---
CLASS_RE  = re.compile(
    r'^\s*(?:public|internal|private|protected)?\s*'
    r'(?:abstract|sealed|static)?\s*(?:class|struct)\s+'
    r'([A-Za-z_]\w*)'
)
NS_RE     = re.compile(r'^//\s*Namespace:\s*(.*)$')
RVA_RE    = re.compile(r'^//\s*RVA:\s*(0x[0-9a-fA-F]+)')
SIG_RE    = re.compile(r'\b([A-Za-z_]\w*)\s*\([^()]*\)')
FIELD_RE  = re.compile(
    r'^\s*(?:public|private|protected|internal)?\s*'
    r'(?:static\s+)?(?:readonly\s+)?'
    r'[\w\.\<\>\[\]]+\s+([A-Za-z_]\w*)\s*;\s*'
    r'//\s*(0x[0-9a-fA-F]+)'
)
STATIC_RE = re.compile(
    r'^\s*public\s+static\s+([A-Za-z_]\w*(?:<[^>]*>)?)\s+([A-Za-z_]\w*)\s*;'
)


def parse_dump(text: str):
    """Return (methods, fields, statics).

    methods: {"Namespace.Class.method": "0xRVA", ...}
    fields:  {"Namespace.Class.field": "0xOFFSET", ...}
    statics: {"Namespace.Class.name": "TypeName", ...}
    """
    lines = text.splitlines()
    ns = ""
    cls = ""
    methods = {}
    fields = {}
    statics = {}
    pending_rva = None

    for line in lines:
        s = line.strip()
        if not s:
            continue

        m = NS_RE.match(s)
        if m:
            ns = m.group(1).strip()
            continue

        mc = CLASS_RE.match(s)
        if mc:
            cls = mc.group(1)
            pending_rva = None
            continue

        mr = RVA_RE.match(s)
        if mr:
            pending_rva = mr.group(1)
            continue

        # Field (instance or static, with offset comment)
        mf = FIELD_RE.match(s)
        if mf and cls:
            fname, foff = mf.group(1), mf.group(2)
            fkey = f"{ns}.{cls}.{fname}" if ns else f"{cls}.{fname}"
            fields[fkey] = foff
            continue

        # Public static field (no offset needed)
        ms = STATIC_RE.match(s)
        if ms and cls:
            stype, sname = ms.group(1), ms.group(2)
            skey = f"{ns}.{cls}.{sname}" if ns else f"{cls}.{sname}"
            statics[skey] = stype
            continue

        # Method signature consumes pending_rva
        if pending_rva and "(" in s and ")" in s and not s.startswith("//"):
            mm = SIG_RE.search(s)
            if mm and cls:
                mname = mm.group(1)
                mkey = f"{ns}.{cls}.{mname}" if ns else f"{cls}.{mname}"
                methods[mkey] = pending_rva
                pending_rva = None
            continue

    return methods, fields, statics


def extract(text: str):
    methods, fields, statics = parse_dump(text)

    flat = {}
    ambiguous = {}

    # --- Class-bound methods ---
    for cls, wanted in WANTED_CLASS_METHODS.items():
        for m in wanted:
            hits = []
            for k, v in methods.items():
                parts = k.split(".")
                if len(parts) < 2:
                    continue
                if parts[-2] == cls and parts[-1] == m:
                    hits.append({"full": k, "rva": v})
            if len(hits) == 1:
                flat[f"{cls}.{m}"] = hits[0]["rva"]
            elif len(hits) > 1:
                ambiguous[f"{cls}.{m}"] = hits
                flat[f"{cls}.{m}"] = hits[0]["rva"]

    # --- Name-bound methods (Player family) ---
    for name in WANTED_BY_NAME:
        hits = []
        for k, v in methods.items():
            if not k.endswith("." + name):
                continue
            parts = k.split(".")
            cls = parts[-2] if len(parts) >= 2 else ""
            ns = ".".join(parts[:-2])
            hits.append({
                "full": k,
                "namespace": ns,
                "class": cls,
                "method": name,
                "rva": v,
            })
        if not hits:
            continue
        clean = [h for h in hits
                 if not any(tok in h["class"] or tok in h["namespace"]
                            for tok in HUD_SKIP_TOKENS)]
        if len(clean) == 1:
            flat[name] = clean[0]["rva"]
        elif len(clean) > 1:
            ambiguous[name] = clean
            flat[name] = clean[0]["rva"]
        elif hits:
            ambiguous[name] = hits
            flat[name] = hits[0]["rva"]

    # --- Field candidates ---
    field_candidates = {}
    for group, names in FIELD_HINTS.items():
        for fkey, foff in fields.items():
            fname = fkey.split(".")[-1]
            if fname in names:
                field_candidates.setdefault(group, []).append({
                    "field": fkey,
                    "offset": foff,
                })

    # --- Static singleton candidates ---
    static_singletons = []
    for skey, stype in statics.items():
        parts = skey.split(".")
        scls = parts[-2] if len(parts) >= 2 else ""
        if stype == scls:
            static_singletons.append(skey)

    out = {
        "meta": {
            "method_count": len(methods),
            "field_count": len(fields),
            "static_count": len(statics),
        },
        "flat": flat,
        "ambiguous": ambiguous,
        "field_candidates": field_candidates,
        "static_singleton_candidates": static_singletons,
    }
    return out


def main():
    if len(sys.argv) < 3:
        print(
            "usage: extract_offsets.py <dump.cs> [<script.json>] <output.json>",
            file=sys.stderr,
        )
        sys.exit(1)

    if len(sys.argv) == 3:
        dump_path, out_path = sys.argv[1], sys.argv[2]
    else:
        dump_path, out_path = sys.argv[1], sys.argv[3]

    text = Path(dump_path).read_text(encoding="utf-8", errors="ignore")
    out = extract(text)

    Path(out_path).write_text(
        json.dumps(out, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    print(f"[+] methods:   {out['meta']['method_count']}")
    print(f"[+] fields:    {out['meta']['field_count']}")
    print(f"[+] statics:   {out['meta']['static_count']}")
    print(f"[+] flat:      {len(out['flat'])}")
    print(f"[+] ambiguous: {len(out['ambiguous'])}")
    print()
    print("=== flat ===")
    for k, v in out["flat"].items():
        print(f"  {k} = {v}")
    if out["ambiguous"]:
        print()
        print(f"=== ambiguous ({len(out['ambiguous'])}) ===")
        for k, arr in out["ambiguous"].items():
            print(f"  {k}:")
            for h in arr:
                print(f"    {h.get('full', '?')}")


if __name__ == "__main__":
    main()
