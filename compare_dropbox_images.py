#!/usr/bin/env python3
"""Read-only comparison of Dropbox review inbox images against the full archive."""
from __future__ import annotations
import csv, hashlib, io, json, os, re, sys, unicodedata
from pathlib import Path, PurePosixPath
import dropbox
from dropbox.files import FileMetadata
from PIL import Image, ImageOps
import imagehash

APP_KEY=os.environ["DROPBOX_APP_KEY"]
APP_SECRET=os.environ["DROPBOX_APP_SECRET"]
REFRESH_TOKEN=os.environ["DROPBOX_REFRESH_TOKEN"]
COMPARE_FOLDER="Входящие_новые_фото_сравнение"
INBOX_FOLDER="Входящие_новые_фото"
VALID={".jpg",".jpeg",".png",".webp"}
OUT=Path("comparison-report")
OUT.mkdir(exist_ok=True)

def list_all(dbx):
    r=dbx.files_list_folder("",recursive=True,include_deleted=False)
    items=list(r.entries)
    while r.has_more:
        r=dbx.files_list_folder_continue(r.cursor); items.extend(r.entries)
    return [x for x in items if isinstance(x,FileMetadata) and PurePosixPath(x.path_display).suffix.lower() in VALID]

def digest(data): return hashlib.sha256(data).hexdigest()
def phash(data):
    with Image.open(io.BytesIO(data)) as im:
        return str(imagehash.phash(ImageOps.exif_transpose(im).convert("RGB"),hash_size=8))
def norm(s):
    s=unicodedata.normalize("NFC",Path(s).stem).casefold()
    s="".join(c for c in s if c.isalnum() or c.isspace())
    return " ".join(s.split())
def main():
    dbx=dropbox.Dropbox(oauth2_refresh_token=REFRESH_TOKEN,app_key=APP_KEY,app_secret=APP_SECRET)
    entries=list_all(dbx)
    prefix="/"+COMPARE_FOLDER+"/"
    candidates=[e for e in entries if e.path_display.startswith(prefix)]
    # Neither intake folder is ever considered a reference or a publishable source.
    reference=[e for e in entries if not e.path_display.startswith(prefix)
               and not e.path_display.startswith("/"+INBOX_FOLDER+"/")]
    if not candidates:
        raise RuntimeError(f"No images found in /{COMPARE_FOLDER}")
    print(f"Reference images: {len(reference)}; comparison images: {len(candidates)}")
    index=[]
    for i,e in enumerate(reference,1):
        _,res=dbx.files_download(e.path_lower); data=res.content
        index.append({"path":e.path_display,"name":e.name,"sha256":digest(data),"phash":phash(data),"norm":norm(e.name)})
        if i%50==0: print(f"Indexed {i}/{len(reference)} reference images")
    results=[]
    for i,e in enumerate(candidates,1):
        _,res=dbx.files_download(e.path_lower); data=res.content
        h=digest(data); p=phash(data); n=norm(e.name)
        exact=[x for x in index if x["sha256"]==h]
        distances=sorted(((imagehash.hex_to_hash(p)-imagehash.hex_to_hash(x["phash"]),x) for x in index),key=lambda item:item[0])
        close=[(d,x) for d,x in distances if d<=8]
        name_hits=[x for x in index if n and (n==x["norm"] or n in x["norm"] or x["norm"] in n)]
        if exact:
            status="EXACT_MATCH"
            matches=[{"path":x["path"],"distance":0,"reason":"SHA-256"} for x in exact[:10]]
        elif close and close[0][0]<=4:
            status="VISUAL_REVIEW"
            matches=[{"path":x["path"],"distance":int(d),"reason":"pHash; manual visual confirmation required"} for d,x in close[:5]]
        elif close or name_hits:
            status="UNCERTAIN"
            pool=close[:5] if close else [(None,x) for x in name_hits[:5]]
            matches=[{"path":x["path"],"distance":None if d is None else int(d),"reason":"possible visual/name match; review"} for d,x in pool]
        else:
            status="NO_MATCH"
            matches=[]
        results.append({"incoming_path":e.path_display,"filename":e.name,"status":status,"sha256":h,"phash":p,"matches":matches})
        print(f"[{i}/{len(candidates)}] {status}: {e.name}")
    payload={"policy":"Read-only. pHash/name similarities are review signals, never automatic proof. No Dropbox files moved or deleted.",
             "reference_count":len(reference),"comparison_count":len(candidates),"results":results}
    (OUT/"comparison.json").write_text(json.dumps(payload,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    with (OUT/"comparison.csv").open("w",newline="",encoding="utf-8-sig") as f:
        w=csv.writer(f); w.writerow(["status","incoming_path","filename","match_path","phash_distance","reason"])
        for r in results:
            if r["matches"]:
                for m in r["matches"]: w.writerow([r["status"],r["incoming_path"],r["filename"],m["path"],m["distance"],m["reason"]])
            else: w.writerow([r["status"],r["incoming_path"],r["filename"],"","",""])
    counts={s:sum(x["status"]==s for x in results) for s in ("EXACT_MATCH","VISUAL_REVIEW","UNCERTAIN","NO_MATCH")}
    print("Summary:",json.dumps(counts,ensure_ascii=False))
if __name__=="__main__":
    try: main()
    except Exception as exc:
        print(f"COMPARISON FAILED: {exc}",file=sys.stderr); sys.exit(1)
