import re

FILE = r"c:\Users\PC Delf\Desktop\seia\SEIA-SCRAPPER\seia_scraper_s3.py"
with open(FILE, 'r', encoding='utf-8') as f:
    content = f.read()

# Extract Section C (Expediente)
section_c_pattern = re.compile(r'(            # C\. EXPEDIENTE DOCUMENTS.*?)(            # D\. ICE EMBEDDED OBSERVATIONS)', re.DOTALL)
match_c = section_c_pattern.search(content)
if not match_c:
    raise Exception("Could not find Section C")

section_c_text = match_c.group(1)
content = content.replace(section_c_text, "")

# Insert Section C BEFORE Section B
section_b_pattern = re.compile(r'(            # B\. UPSERT PAC OBSERVATIONS)')
match_b = section_b_pattern.search(content)
if not match_b:
    raise Exception("Could not find Section B")

# We also need to build `expediente_files_metadata` during Section C
# to pass to analyze_observation_with_openai
replacement_c = section_c_text.replace(
    "# C. EXPEDIENTE DOCUMENTS (download, S3, backend, embeddings)",
    "# B. EXPEDIENTE DOCUMENTS (download, S3, backend, embeddings)\n            expediente_files_metadata = []"
).replace(
    "ed_action, ed_id = backend.upsert_document(edoc_payload)",
    "ed_action, ed_id = backend.upsert_document(edoc_payload)\n                        expediente_files_metadata.append({'name': edoc_final_name, 'drive_url': build_s3_url(S3_BUCKET_NAME, build_s3_key(exp_storage_prefix, edoc_final_name))})"
)

# And change B to C
replacement_b = content[:match_b.start()] + replacement_c + "\n            # C. UPSERT PAC OBSERVATIONS" + content[match_b.end() + 29:]

# Update analyze_observation_with_openai call
final_content = replacement_b.replace(
    "expediente_files=[], creds=creds",
    "expediente_files=expediente_files_metadata, creds=creds"
)

with open(FILE, 'w', encoding='utf-8') as f:
    f.write(final_content)

print("seia_scraper_s3.py patched: sections reordered and expediente_files passed.")
