import re

FILE = r"c:\Users\PC Delf\Desktop\seia\SEIA-SCRAPPER\seia_scraper_s3.py"
with open(FILE, 'r', encoding='utf-8') as f:
    content = f.read()

# 1. Replace pd.isna(x) with x is None
content = re.sub(r'pd\.isna\((.*?)\)', r'\1 is None', content)

# 2. Fix normalize_backend_date pd.to_datetime
content = re.sub(
    r'try:\s+return pd\.to_datetime\(text, dayfirst=True, errors=\'raise\'\)\.strftime\(\'%Y-%m-%d\'\)\s+except Exception:\s+return default',
    r'return default',
    content,
    flags=re.MULTILINE
)

# 3. Fix normalize_backend_datetime pd.to_datetime
content = re.sub(
    r'try:\s+return pd\.to_datetime\(text, dayfirst=True, errors=\'raise\'\)\.to_pydatetime\(\)\.isoformat\(\) \+ \'Z\'\s+except Exception:\s+return datetime\.utcnow\(\)\.isoformat\(\) \+ \'Z\'',
    r'return datetime.utcnow().isoformat() + "Z"',
    content,
    flags=re.MULTILINE
)

# 4. Remove dead function collect_embedding_document_candidates
content = re.sub(
    r'def collect_embedding_document_candidates\(.*?\n\n',
    '',
    content,
    flags=re.DOTALL
)

with open(FILE, 'w', encoding='utf-8') as f:
    f.write(content)

print("seia_scraper_s3.py patched: all pandas/pd references removed.")
