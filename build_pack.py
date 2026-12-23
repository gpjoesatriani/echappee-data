"""Construit le paquet de données cyclistes publié dans docs/.

Source : le service officiel de Wikidata (CC0). Aucune donnée n'est publiée si la collecte échoue.

    python build_pack.py          collecte complète
    python build_pack.py --auto   complète si la dernière a 7 jours ; sinon, seulement les courses en cours
                                  ou finies depuis 3 jours au plus ; sinon rien
"""
import datetime as dt
import gzip
import hashlib
import json
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import wikidata

ROOT = Path(__file__).resolve().parent
DOCS = ROOT / "docs"
MANIFEST = DOCS / "update.json"
TODAY = dt.date.today()
RECENT = (TODAY - dt.timedelta(days=420)).isoformat()
MAX_FAILURE_RATE = 0.10
STATE = ROOT / "state.json"  # date de la dernière collecte complète réussie
FULL_EVERY = 7  # jours
AFTER_RACE = 3  # jours : les bénévoles de Wikidata complètent parfois les résultats avec retard

TDF, GIRO, VUELTA = "Q33881", "Q33861", "Q33937"
MONUMENTS = ["Q33951", "Q33970", "Q33992", "Q34009", "Q34032"]
GRAND_TOURS = [TDF, GIRO, VUELTA]
WORLDS = "Q13603535"
SEIXAS = "Q125848633"
BIG_RACES = GRAND_TOURS + MONUMENTS + [WORLDS]
HISTORIC_ISO = {"Q29999": "NL", "Q172579": "IT", "Q174193": "GB", "Q15180": "RU",
                "Q55": "NL"}  # Pays-Bas : Wikidata réserve le code NL au royaume (Q29999)

RACE_QUERIES = ["header", "race_editions", "race_stagewins", "race_gaps", "race_nostagewin", "race_longest_stages"]
EDITION_QUERIES = ["header", "edition_stages", "ranking", "jerseys", "edition_teams"]
RIDER_QUERIES = ["rider", "rider_teams", "rider_wins", "rider_rankings", "rider_starts"]
TEAM_QUERIES = ["header", "team_seasons", "team_names", "team_riders"]
BATCH_SIZE = {"rider_wins": 40, "rider_rankings": 60, "team_riders": 40, "header": 80,
              "race_editions": 8, "race_stagewins": 8, "race_gaps": 20, "race_nostagewin": 8, "race_longest_stages": 4}

results: dict[str, dict] = {}
calls = failures = 0


def key(name, id_=None, ids=None):
    return f"{name}|{id_ or ''}|{','.join(ids or [])}"


def is_q(x):
    return isinstance(x, str) and x.startswith("Q") and x[1:].isdigit()


def rows(name, id_=None, ids=None):
    r = results.get(key(name, id_, ids))
    return [dict(zip(r["v"], x)) for x in r["r"]] if r else []


def fetch(jobs, label):
    global calls, failures
    todo = [j for j in dict.fromkeys(jobs) if key(*j) not in results]
    tasks, grouped = [], {}
    for n, i, ids in todo:
        if n in wikidata.BATCHABLE and i and not ids:
            grouped.setdefault(n, []).append(i)
        else:
            tasks.append(("one", n, i, ids))
    for n, lst in grouped.items():
        size = BATCH_SIZE.get(n, 100)
        tasks += [("batch", n, lst[k:k + size], None) for k in range(0, len(lst), size)]
    print(f"[{label}] {len(todo)} requêtes, {len(tasks)} appels", flush=True)

    def go(t):
        kind, n, i, ids = t
        t0 = time.monotonic()
        res = wikidata.run_batch(n, i) if kind == "batch" else wikidata.run(n, i, list(ids) if ids else None)
        print(f"  {n} : {time.monotonic() - t0:.0f} s", flush=True)
        return t, res

    with ThreadPoolExecutor(1) as pool:
        for fut in as_completed([pool.submit(go, t) for t in tasks]):
            calls += 1
            try:
                (kind, n, i, ids), res = fut.result()
            except Exception as e:
                failures += 1
                print("  échec", str(e)[:120], flush=True)
                continue
            if kind == "batch":
                for one, r in res.items():
                    results[key(n, one)] = r
            else:
                results[key(n, i, ids)] = res


def tidy(entries: dict) -> dict:
    """Une seule écriture par nombre (« 10.0 » et « 10 », 11.3611111 plus ou moins arrondi) :
    sans cela, chaque différence d'écriture passerait pour une nouveauté."""
    def one(x):
        if not isinstance(x, str) or not re.fullmatch(r"-?\d+\.\d+", x):
            return x
        if len(x.split(".")[1]) > 6:
            x = f"{float(x):.6f}"
        return x.rstrip("0").rstrip(".")
    for v in entries.values():
        v["r"] = [[one(x) for x in r] for r in v["r"]]
    return entries


def active_races(cal: dict) -> dict[str, dt.date]:
    """Courses en cours ou tout juste finies : {identifiant: date de départ}."""
    out = {}
    for r in cal["races"]:
        if r.get("qid") and r.get("start"):
            start = dt.date.fromisoformat(r["start"][:10])
            end = dt.date.fromisoformat((r.get("end") or r["start"])[:10])
            if start <= TODAY <= end + dt.timedelta(days=AFTER_RACE):
                out[r["qid"]] = min(start, out.get(r["qid"], start))
    return out


def full_is_due() -> bool:
    if not STATE.exists():
        return True
    last = dt.date.fromisoformat(json.loads(STATE.read_text(encoding="utf-8"))["full"])
    return (TODAY - last).days >= FULL_EVERY


def mark_full() -> None:
    STATE.write_text(json.dumps({"full": TODAY.isoformat()}) + "\n", encoding="utf-8")


def previous_pack() -> tuple[dict, int]:
    if not MANIFEST.exists():
        return {}, 1
    data = json.loads(MANIFEST.read_text(encoding="utf-8")).get("data")
    if not data:
        return {}, 1
    with gzip.open(DOCS / data["url"], "rt", encoding="utf-8") as f:
        return json.load(f), int(data["version"])


def keep_good_values(old: dict) -> None:
    """Une réponse vide ou amputée de moitié ressemble à une panne : on garde l'ancienne."""
    for k, was in old.items():
        now = results.get(k)
        if now is None or (was["r"] and len(now["r"]) < len(was["r"]) / 2):
            results[k] = was


def nationalities(people) -> dict:
    people = sorted(p for p in people if is_q(p))
    chunks = [tuple(people[i:i + 300]) for i in range(0, len(people), 300)]
    fetch([("nationality", None, c) for c in chunks], "nationalités")
    nat = {}
    for c in chunks:
        by = {}
        for x in rows("nationality", None, c):
            by.setdefault(x["p"], []).append(x)
        for p, rs in by.items():
            iso = next((x["sIso"] for x in rs if x.get("sIso")), None) \
                or next((HISTORIC_ISO[x["s"]] for x in rs if x.get("s") in HISTORIC_ISO), None) \
                or next((x["cIso"] for x in rs if x.get("cIso")), None) \
                or next((HISTORIC_ISO[x["c"]] for x in rs if x.get("c") in HISTORIC_ISO), None)
            if iso:
                nat[p] = iso
        results.pop(key("nationality", None, c), None)
    return nat


def summary(old: dict) -> list[str]:
    """Ce qui est vraiment nouveau pour un fan : les courses courues depuis le dernier paquet.
    Les retouches de Wikidata sur des éditions anciennes (date précisée, podium complété)
    sont seulement comptées, sans les nommer comme des « résultats »."""
    if not old:
        return ["Résultats, classements et équipes de la saison actualisés"]
    lines, new_results, fixed = [], [], set()
    for k, now in results.items():
        if not k.startswith("race_editions|"):
            continue
        was_rows = old.get(k, {}).get("r", [])
        was = {tuple(r) for r in was_rows}
        v = now["v"]
        won_before = {r[v.index("ed")] for r in was_rows if r[v.index("w")]}
        for r in now["r"]:
            if tuple(r) in was:
                continue
            row = dict(zip(v, r))
            if not (row.get("w") and row.get("edLabel")):
                continue
            d = (row.get("date") or "")[:10]
            if row["ed"] not in won_before and RECENT <= d <= TODAY.isoformat():
                new_results.append(row["edLabel"])
            else:
                fixed.add(row["ed"])
    new_results = list(dict.fromkeys(new_results))
    if new_results:
        extra = f" et {len(new_results) - 3} autres" if len(new_results) > 3 else ""
        lines.append("Nouveaux résultats : " + ", ".join(new_results[:3]) + extra)
    moved = sum(1 for k, now in results.items()
                if k.startswith("rider_teams|") and k in old
                and sorted(map(tuple, old[k]["r"])) != sorted(map(tuple, now["r"])))
    if moved:
        lines.append(f"{moved} fiche{'s' if moved > 1 else ''} coureur avec un changement d'équipe")
    if fixed:
        n = len(fixed)
        lines.append(f"Archives : {n} édition{'s' if n > 1 else ''} corrigée{'s' if n > 1 else ''} ou complétée{'s' if n > 1 else ''} par les bénévoles de Wikidata")
    return lines or ["Fiches coureurs et classements complétés"]


def fingerprint(pack: dict) -> str:
    """Le serveur peut renvoyer les lignes dans un autre ordre : ce n'est pas une nouveauté."""
    entries = {k: [v["v"], sorted(json.dumps(r, ensure_ascii=False) for r in v["r"])]
               for k, v in pack.get("entries", {}).items()}
    canon = json.dumps([entries, pack.get("index"), pack.get("nat")], ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


def main() -> int:
    cal = json.loads((ROOT / "races.json").read_text(encoding="utf-8"))
    races = list(dict.fromkeys([r["qid"] for r in cal["races"] if r.get("qid")] + [h["qid"] for h in cal.get("history", [])]))
    active = active_races(cal)
    full = "--auto" not in sys.argv or full_is_due()
    if not full:
        if not active:
            print("Aucune course en ce moment : rien à faire.", flush=True)
            return 0
        races = list(active)
    print("Collecte complète" if full else "Courses du moment : " + ", ".join(races), flush=True)
    old_pack, version = previous_pack()
    old = tidy(old_pack.get("entries", {}))

    fetch([(n, r, None) for r in races for n in RACE_QUERIES] + [
        ("pantheon_gt", None, None), ("pantheon_monuments", None, None), ("pantheon_gt_stages", None, None),
        ("pantheon_worlds", None, None), ("winners_multi", None, tuple(BIG_RACES)),
        ("speeds_multi", None, tuple(GRAND_TOURS + MONUMENTS)),
    ], "courses")

    editions = {}
    for r in races:
        for e in rows("race_editions", r):
            d = (e.get("date") or "")[:10]
            since = RECENT if full else (active[r] - dt.timedelta(days=3)).isoformat()
            if is_q(e.get("ed")) and d and since <= d <= TODAY.isoformat():
                editions[e["ed"]] = e.get("edLabel")
    fetch([(n, e, None) for e in editions for n in EDITION_QUERIES], "éditions récentes")

    riders = {SEIXAS}
    for e in editions:
        riders |= {x.get("w") for x in rows("edition_stages", e)}
        riders |= {x.get("w") for x in rows("jerseys", e)}
        for x in rows("ranking", e):
            try:
                if float(x.get("rank") or 99) <= 10:
                    riders.add(x.get("r"))
            except ValueError:
                pass
    riders = {r for r in riders if is_q(r)}
    fetch([(n, r, None) for r in sorted(riders) for n in RIDER_QUERIES], "coureurs")

    teams = {x.get("team") for r in riders for x in rows("rider_teams", r)
             if not x.get("end") or x["end"][:10] >= RECENT}
    for e in editions:
        teams |= {x.get("team") for x in rows("edition_teams", e)}
    teams = {t for t in teams if is_q(t)}
    fetch([(n, t, None) for t in sorted(teams) for n in TEAM_QUERIES], "équipes")

    nat = old_pack.get("nat", {}) | nationalities(riders)
    print(f"{calls} appels, {failures} échecs", flush=True)
    if not calls or failures / calls > MAX_FAILURE_RATE:
        print("Trop d'échecs : rien n'est publié.", flush=True)
        return 1

    # Les libellés manquants en français viennent des autres langues
    for prefix, ids in (("rider", riders), ("header", set(races) | set(editions) | teams)):
        missing = [i for i in ids if (r := results.get(key(prefix, i))) and r["r"] and r["r"][0][r["v"].index("label")] is None]
        names = wikidata.labels(missing)
        for i in missing:
            r = results[key(prefix, i)]
            r["r"][0][r["v"].index("label")] = names.get(i)

    index = {x[0]: x for x in old_pack.get("index") or []}
    for r in races:
        h = (rows("header", r) or [{}])[0]
        if h.get("label"):
            index[r] = [r, h["label"], "race", h.get("desc"), h.get("logo") or h.get("img")]
    for e, label in editions.items():
        if label and is_q(e):
            index[e] = [e, label, "edition", None, None]
    for r in riders:
        h = (rows("rider", r) or [{}])[0]
        if h.get("label"):
            index[r] = [r, h["label"], "rider", h.get("desc"), h.get("img")]
    for t in teams:
        h = (rows("header", t) or [{}])[0]
        if h.get("label"):
            index[t] = [t, h["label"], "team", h.get("desc"), h.get("logo") or h.get("img")]

    tidy(results)
    keep_good_values(old)
    # Une réponse vide ne doit jamais masquer les données déjà présentes dans l'appli
    for k in [k for k, v in results.items() if not v["r"]]:
        del results[k]
    if full:
        mark_full()
    body = {"entries": results, "index": sorted(index.values(), key=lambda x: x[0]), "nat": dict(sorted(nat.items()))}
    if old_pack and fingerprint(old_pack) == fingerprint(body):
        print("Rien de nouveau.", flush=True)
        return 0

    version += 1
    pack = {"version": version, "date": TODAY.isoformat(), **body}
    DOCS.mkdir(exist_ok=True)
    name = f"data-{version}.json.gz"
    raw = gzip.compress(json.dumps(pack, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), 9, mtime=0)
    (DOCS / name).write_bytes(raw)
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8")) if MANIFEST.exists() else {}
    manifest["data"] = {"version": version, "date": TODAY.isoformat(), "url": name,
                        "sha256": hashlib.sha256(raw).hexdigest(), "size": len(raw), "summary": summary(old)}
    MANIFEST.write_text(json.dumps(manifest, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    for f in DOCS.glob("data-*.json.gz"):
        if f.name != name:
            f.unlink()
    print(f"Paquet {version} : {len(results)} réponses, {len(raw) / 1e6:.2f} Mo", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
