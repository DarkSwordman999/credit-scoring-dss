"""Read the public Bondora workbook without retaining post-origination predictors."""
import argparse,csv,hashlib,zipfile
from pathlib import Path
from lxml import etree
import pandas as pd
NS="{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
FIELDS={"A":"loan_issued_at","B":"country","E":"issued_amount","H":"initial_interest_rate",
        "Z":"initial_loan_duration","AA":"combined_income","AB":"has_default_within_12_months","AD":"customer_risk_rating"}

def sha256(path):
    h=hashlib.sha256()
    with open(path,"rb") as f:
        for chunk in iter(lambda:f.read(1024*1024),b""): h.update(chunk)
    return h.hexdigest()

def extract(path,output):
    with zipfile.ZipFile(path) as z:
        strings=["".join(si.itertext()) for si in etree.fromstring(z.read("xl/sharedStrings.xml"))]
        with z.open("xl/worksheets/sheet1.xml") as source, open(output,"w",newline="",encoding="utf-8") as dest:
            w=csv.writer(dest); w.writerow(FIELDS.values()); header=False
            for _,row in etree.iterparse(source,events=("end",),tag=NS+"row"):
                result={}
                for c in row:
                    ref=c.get("r","").rstrip("0123456789")
                    if ref not in FIELDS: continue
                    v=c.findtext(NS+"v")
                    if v is not None:
                        if c.get("t")=="s": v=strings[int(v)]
                        result[ref]=v
                if not header:
                    if any(result.get(key)!=name for key,name in FIELDS.items()): raise ValueError(f"Unexpected workbook schema: {result}")
                    header=True
                else:
                    w.writerow([result.get(key,"") for key in FIELDS])
                row.clear()
                while row.getprevious() is not None: del row.getparent()[0]

def read(path):
    d=pd.read_csv(path, dtype={"customer_risk_rating":"string"})
    d["loan_issued_at"]=pd.to_datetime(d.loan_issued_at,unit="D",origin="1899-12-30").dt.normalize()
    # Do not define default from current delinquency, repayments, or balances.
    return d

def main():
    p=argparse.ArgumentParser()
    p.add_argument("--xlsx",type=Path,required=True);p.add_argument("--csv",type=Path,required=True)
    a=p.parse_args()
    extract(a.xlsx,a.csv)
    d=read(a.csv);print("sha256",sha256(a.xlsx),"rows",len(d))
    print(d.groupby(d.loan_issued_at.dt.year).agg(n=("loan_issued_at","size"),known=("has_default_within_12_months","count"),
          income=("combined_income","count"),rating=("customer_risk_rating","count"),default_rate=("has_default_within_12_months","mean")).to_string())
if __name__=="__main__":main()
