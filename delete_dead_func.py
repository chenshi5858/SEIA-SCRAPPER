import ast

FILE = r"c:\Users\PC Delf\Desktop\seia\SEIA-SCRAPPER\seia_scraper_s3.py"
with open(FILE, 'r', encoding='utf-8') as f:
    lines = f.readlines()

with open(FILE, 'r', encoding='utf-8') as f:
    tree = ast.parse(f.read())

to_delete = []
for node in ast.walk(tree):
    if isinstance(node, ast.FunctionDef) and node.name == 'collect_embedding_document_candidates':
        to_delete.append((node.lineno, node.end_lineno))

# Delete in reverse to not mess up line numbers
for start, end in sorted(to_delete, reverse=True):
    print(f"Deleting function collect_embedding_document_candidates (lines {start}-{end})")
    del lines[start-1:end]

with open(FILE, 'w', encoding='utf-8') as f:
    f.writelines(lines)
