import os
from backend_integration import BackendClient, build_document_payload, build_chunk_payload

client = BackendClient(core_root="http://localhost:8000/api/core", docs_root="http://localhost:8000/api/docs")

# 1. Upsert Document
doc_payload = build_document_payload(
    project_case_id=936,
    original_filename="test_doc.pdf",
    bucket_key="docs/test_doc.pdf",
    title="Test Document",
    sea_submitted_at="2023-01-01",
    uploaded_by="Tester",
)
act, doc_id = client.upsert_document(doc_payload)
print(f"Document upserted: {act} (ID: {doc_id})")

# 2. Upsert Chunk
if doc_id:
    chunk_payload = build_chunk_payload(
        document_id=doc_id,
        chunk_index=0,
        text_content="Este es un chunk de prueba",
        embedding=[0.1] * 1536
    )
    c_act, c_id = client.upsert_document_chunk(chunk_payload)
    print(f"Chunk upserted: {c_act} (ID: {c_id})")
