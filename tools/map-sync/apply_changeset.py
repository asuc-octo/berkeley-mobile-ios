#!/usr/bin/env python3
"""
Apply (or roll back) a map_sync change set to Firestore.

  # 1. generate
  python3 map_sync.py --out runs/report --changeset runs/changeset.json
  # 2. dry run: backs up the collection, checks preconditions, prints the plan
  python3 apply_changeset.py runs/changeset.json
  # 3. write
  python3 apply_changeset.py runs/changeset.json --credentials sa.json --yes
  # undo using the backup the apply step wrote
  python3 apply_changeset.py runs/changeset.json --credentials sa.json --restore runs/backup-....json --yes

Writes need admin credentials: a service-account JSON (Firebase console →
Project settings → Service accounts) or Application Default Credentials.
Requires `pip install firebase-admin` for --yes; dry runs are stdlib-only.

Safety:
  * full typed backup of the collection is written before any change;
  * every delete/update target must exist and every add id must be free;
  * aborts if a tag would lose more than --max-delete-frac of its docs;
  * updates only touch the listed fields; adds use create() (never overwrite).
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import map_sync as ms  # noqa: E402


def typed_to_py(v: dict):
    t, x = next(iter(v.items()))
    if t == "mapValue":
        return {k: typed_to_py(y) for k, y in x.get("fields", {}).items()}
    if t == "arrayValue":
        return [typed_to_py(y) for y in x.get("values", [])]
    if t == "integerValue":
        return int(x)
    if t == "doubleValue":
        return float(x)  # keep doubles as doubles on restore
    if t == "nullValue":
        return None
    if t in ("stringValue", "booleanValue"):
        return x
    raise ValueError(f"unsupported Firestore type in backup: {t}")


def backup_collection(name: str, key: str, out_dir: Path) -> tuple[Path, dict[str, dict]]:
    import urllib.parse
    docs, tok = [], ""
    base = f"https://firestore.googleapis.com/v1/projects/{ms.PROJECT}/databases/(default)/documents/{urllib.parse.quote(name)}"
    while True:
        q = {"pageSize": 300, "key": key, **({"pageToken": tok} if tok else {})}
        d = ms.get_json(f"{base}?{urllib.parse.urlencode(q)}")
        docs += d.get("documents", [])
        tok = d.get("nextPageToken")
        if not tok:
            break
    path = out_dir / f"backup-{name.replace(' ', '_')}-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}.json"
    path.write_text(json.dumps(docs, indent=1, ensure_ascii=False))
    return path, {d["name"].rsplit("/", 1)[1]: d for d in docs}


def load_backup(path: Path) -> dict[str, dict]:
    return {d["name"].rsplit("/", 1)[1]: d for d in json.loads(path.read_text())}


def check(cs: dict, live: dict[str, dict], max_frac: float) -> list[str]:
    errs = []
    for op in cs["delete"] + cs["update"]:
        if op["id"] not in live:
            errs.append(f"{op['id']!r} no longer exists")
    for op in cs["add"]:
        if op["id"] in live:
            errs.append(f"add id {op['id']!r} already exists")
    per_tag = Counter(typed_to_py(d["fields"]["tag"]) for d in live.values() if "tag" in d.get("fields", {}))
    for tag, n in Counter(op["tag"] for op in cs["delete"]).items():
        if per_tag[tag] and n / per_tag[tag] > max_frac:
            errs.append(f"would delete {n}/{per_tag[tag]} '{tag}' docs (> {max_frac:.0%}); likely a parser problem")
    return errs


def client(credentials: str | None):
    import firebase_admin
    from firebase_admin import credentials as fcred, firestore
    cred = fcred.Certificate(credentials) if credentials else fcred.ApplicationDefault()
    firebase_admin.initialize_app(cred, {"projectId": ms.PROJECT})
    return firestore.client()


def commit(db, ops):
    """ops: list of (kind, doc_id, payload). Batched ≤ 400 writes."""
    coll = db.collection(ms.MAP_COLLECTION)
    for i in range(0, len(ops), 400):
        batch = db.batch()
        for kind, doc_id, payload in ops[i:i + 400]:
            ref = coll.document(doc_id)
            if kind == "delete":
                batch.delete(ref)
            elif kind == "update":
                batch.update(ref, payload)
            elif kind == "create":
                batch.create(ref, payload)
            elif kind == "set":
                batch.set(ref, payload)
        batch.commit()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("changeset")
    ap.add_argument("--credentials", help="service-account JSON (default: Application Default Credentials)")
    ap.add_argument("--yes", action="store_true", help="actually write (otherwise dry run)")
    ap.add_argument("--restore", help="backup JSON written by a previous apply: undo that change set")
    ap.add_argument("--max-delete-frac", type=float, default=0.5)
    a = ap.parse_args()

    cs_path = Path(a.changeset)
    cs = json.loads(cs_path.read_text())
    key = ms.find_api_key()

    if a.restore:
        backup = load_backup(Path(a.restore))
        ops = [("delete", op["id"], None) for op in cs["add"]]
        ops += [("set", op["id"], typed_to_py({"mapValue": backup[op["id"]]}))
                for op in cs["delete"] + cs["update"]]
        print(f"restore plan: delete {len(cs['add'])} added docs, rewrite {len(ops) - len(cs['add'])} docs from {a.restore}")
    else:
        bpath, live = backup_collection(ms.MAP_COLLECTION, key, cs_path.parent)
        print(f"backup: {bpath} ({len(live)} docs)")
        errs = check(cs, live, a.max_delete_frac)
        if errs:
            print("ABORT — preconditions failed:\n  " + "\n  ".join(errs))
            return 2
        ops = [("delete", op["id"], None) for op in cs["delete"]]
        ops += [("update", op["id"], op["set"]) for op in cs["update"]]
        ops += [("create", op["id"], op["doc"]) for op in cs["add"]]
        print("plan:", dict(Counter(k for k, *_ in ops)))
        for tag, n in sorted(Counter((op["tag"], k) for k in ("delete", "update", "add") for op in cs[k]).items()):
            print(f"  {tag[1]:6} {tag[0]:28} {n}")

    if not a.yes:
        print("dry run — re-run with --yes (and --credentials) to write.")
        return 0
    db = client(a.credentials)
    commit(db, ops)
    print(f"committed {len(ops)} writes to '{ms.MAP_COLLECTION}'.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
