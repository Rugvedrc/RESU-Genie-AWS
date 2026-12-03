"""
Qdrant vector search service.

  - One collection, 1024-dim cosine vectors (matches Titan Embed Text v2)
  - Every point carries a resume_id payload; all reads and deletes filter on it,
    so one resume's chunks never leak into another's results
  - Works with a local Qdrant container, a self-hosted server or Qdrant Cloud
"""

import os
import uuid
from functools import lru_cache

from qdrant_client import QdrantClient, models

QDRANT_URL = os.getenv('QDRANT_URL', 'http://localhost:6333')
QDRANT_API_KEY = os.getenv('QDRANT_API_KEY') or None
COLLECTION_NAME = os.getenv('QDRANT_COLLECTION', 'resu-genie-vectors')
VECTOR_DIM = 1024  # Titan Embed Text v2 output dimension

# Fixed namespace so the same chunk always gets the same point id.
_ID_NAMESPACE = uuid.UUID('6f1d3c52-5d0e-4c1b-9a55-0c9f5a3a7e10')


@lru_cache(maxsize=1)
def _client() -> QdrantClient:
    """Shared client. QDRANT_URL=':memory:' runs Qdrant in-process (tests)."""
    if QDRANT_URL == ':memory:':
        return QdrantClient(':memory:')
    return QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY, timeout=30)


def ensure_collection_exists() -> None:
    """Create the collection and the resume_id payload index if missing."""
    client = _client()
    if not client.collection_exists(COLLECTION_NAME):
        try:
            client.create_collection(
                collection_name=COLLECTION_NAME,
                vectors_config=models.VectorParams(
                    size=VECTOR_DIM,
                    distance=models.Distance.COSINE,
                ),
                hnsw_config=models.HnswConfigDiff(m=24, ef_construct=128),
            )
            print(f"[Qdrant] Created collection: {COLLECTION_NAME}")
        except Exception:
            # Another worker may have created it between the check and the call.
            if not client.collection_exists(COLLECTION_NAME):
                raise

    # Idempotent, so a run interrupted after collection creation is repaired.
    client.create_payload_index(
        collection_name=COLLECTION_NAME,
        field_name='resume_id',
        field_schema=models.PayloadSchemaType.KEYWORD,
    )


def _resume_filter(resume_id: str) -> models.Filter:
    return models.Filter(must=[
        models.FieldCondition(
            key='resume_id', match=models.MatchValue(value=resume_id)
        )
    ])


def chunk_text(text: str, chunk_size: int = 500, overlap: int = 50) -> list[str]:
    """Split resume text into overlapping chunks of words."""
    words = text.split()
    chunks, i = [], 0
    while i < len(words):
        chunks.append(' '.join(words[i:i + chunk_size]))
        i += chunk_size - overlap
    return chunks


def store_embeddings(resume_id: str, raw_text: str, get_embedding_fn) -> None:
    """Chunk the resume, embed each chunk with Titan and upsert into Qdrant."""
    chunks = chunk_text(raw_text)
    if not chunks:
        return
    # Embed first: a Bedrock failure must not leave a half-indexed resume.
    points = [
        models.PointStruct(
            id=str(uuid.uuid5(_ID_NAMESPACE, f'{resume_id}-{i}')),
            vector=get_embedding_fn(chunk),
            payload={'resume_id': resume_id, 'chunk_index': i, 'text': chunk},
        )
        for i, chunk in enumerate(chunks)
    ]
    ensure_collection_exists()
    # Deterministic ids make an SQS redelivery overwrite, not duplicate.
    _client().upsert(collection_name=COLLECTION_NAME, points=points, wait=True)
    print(f"[Qdrant] Indexed {len(points)} chunks for resume_id={resume_id}")


def query_similar_chunks(resume_id: str, query_embedding: list, top_k: int = 5) -> list:
    """Cosine search restricted to one resume."""
    client = _client()
    if not client.collection_exists(COLLECTION_NAME):
        return []
    hits = client.query_points(
        collection_name=COLLECTION_NAME,
        query=query_embedding,
        query_filter=_resume_filter(resume_id),
        limit=top_k,
        with_payload=True,
    ).points
    return [
        {
            'text': h.payload['text'],
            'score': h.score,
            'section': f"Chunk {h.payload['chunk_index']}",
        }
        for h in hits
    ]


def delete_resume_embeddings(resume_id: str) -> None:
    """Delete all vectors for one resume."""
    client = _client()
    if not client.collection_exists(COLLECTION_NAME):
        return
    client.delete(
        collection_name=COLLECTION_NAME,
        points_selector=models.FilterSelector(filter=_resume_filter(resume_id)),
        wait=True,
    )
    print(f"[Qdrant] Deleted embeddings for resume_id={resume_id}")
