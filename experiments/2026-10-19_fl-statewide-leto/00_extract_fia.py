"""Pull COND and TREE rows for the needed plots out of the mounted FIADB (full scans; no indexes)."""
import csv, sqlite3, sys, time
db, plots_txt, table, out = sys.argv[1:5]
cols = {"COND": "STATECD, CONDID, COND_STATUS_CD, CONDPROP_UNADJ, STDAGE, FORTYPCD, BALIVE",
        "TREE": "CONDID, STATUSCD, DIA, TPA_UNADJ"}[table]
need = set(open(plots_txt).read().split())
con = sqlite3.connect(f"file:{db}?mode=ro&immutable=1", uri=True)
print(con.execute(f"select typeof(PLT_CN) from {table} limit 1").fetchone(), flush=True)
t = time.time(); n = kept = 0
with open(out, "w", newline="") as fh:
    w = csv.writer(fh); w.writerow(["PLT_CN"] + [c.strip() for c in cols.split(",")])
    for row in con.execute(f"select CAST(PLT_CN AS TEXT), {cols} from {table}"):
        n += 1
        if row[0] in need:
            w.writerow(row); kept += 1
        if n % 5_000_000 == 0:
            print(f"{n:,} rows scanned, {kept:,} kept, {time.time()-t:,.0f} s", flush=True)
print(f"done {n:,} scanned, {kept:,} kept, {time.time()-t:,.0f} s", flush=True)
