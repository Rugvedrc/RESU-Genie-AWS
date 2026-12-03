"""Runs against an in-process Qdrant and a stubbed Bedrock client (no AWS calls)."""
import io
import json
import os
import sys

os.environ['QDRANT_URL'] = ':memory:'
os.environ.setdefault('AWS_REGION', 'us-east-1')
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import pytest
from botocore.session import get_session
from botocore.validate import validate_parameters

from services import bedrock_service as bedrock
from services import vector_service as vectors


def vec(i):
    v = [0.0] * vectors.VECTOR_DIM
    v[i] = 1.0
    return v


@pytest.fixture(autouse=True)
def fresh_qdrant():
    vectors._client.cache_clear()
    yield
    vectors._client.cache_clear()


class FakeBedrock:
    def __init__(self, text):
        self.text, self.calls = text, []

    def converse(self, **kw):
        # Check the request against the real AWS service model.
        model = get_session().get_service_model('bedrock-runtime')
        validate_parameters(kw, model.operation_model('Converse').input_shape)
        self.calls.append(kw)
        return {'output': {'message': {'content': [{'text': self.text}]}}, 'usage': {'totalTokens': 5}}

    def invoke_model(self, **kw):
        return {'body': io.BytesIO(json.dumps({'embedding': vec(0)}).encode())}


def use(monkeypatch, text):
    fake = FakeBedrock(text)
    monkeypatch.setattr(bedrock, '_bedrock_client', lambda: fake)
    return fake


def test_search_is_isolated_per_resume():
    vectors.store_embeddings('a', 'python aws', lambda t: vec(0))
    vectors.store_embeddings('b', 'java spring', lambda t: vec(0))
    hits = vectors.query_similar_chunks('a', vec(0))
    assert [h['text'] for h in hits] == ['python aws']
    assert hits[0]['score'] == pytest.approx(1.0)


def test_ranking_and_top_k():
    words = ' '.join(f'w{i}' for i in range(1000))
    seen = iter(range(10))
    vectors.store_embeddings('a', words, lambda t: vec(next(seen)))
    hits = vectors.query_similar_chunks('a', vec(1), top_k=1)
    assert len(hits) == 1 and hits[0]['section'] == 'Chunk 1'


def test_reprocessing_does_not_duplicate():
    for _ in range(2):
        vectors.store_embeddings('a', 'python aws', lambda t: vec(0))
    assert len(vectors.query_similar_chunks('a', vec(0))) == 1


def test_delete_only_removes_one_resume():
    for r in 'ab':
        vectors.store_embeddings(r, 'python', lambda t: vec(0))
    vectors.delete_resume_embeddings('a')
    assert vectors.query_similar_chunks('a', vec(0)) == []
    assert len(vectors.query_similar_chunks('b', vec(0))) == 1


def test_query_before_collection_exists():
    assert vectors.query_similar_chunks('x', vec(0)) == []


def test_default_model_is_nova():
    assert bedrock.LLM_MODEL.startswith('amazon.nova')


def test_parse_handles_code_fences(monkeypatch):
    use(monkeypatch, '```json\n{"summary": "ok"}\n```')
    assert bedrock.parse_resume_with_llm('text') == {'summary': 'ok'}


def test_non_json_reply_raises(monkeypatch):
    use(monkeypatch, 'sorry')
    with pytest.raises(ValueError):
        bedrock.parse_resume_with_llm('text')


def test_chat_history_alternates(monkeypatch):
    fake = use(monkeypatch, 'answer')
    history = [
        {'role': 'assistant', 'content': 'hi'}, {'role': 'user', 'content': 'q1'},
        {'role': 'user', 'content': 'q2'}, {'role': 'assistant', 'content': 'a'},
        {'role': 'user', 'content': 'dangling'},
    ]
    out = bedrock.chat_with_context('new?', [{'text': 'c', 'score': 0.9, 'section': 'Chunk 0'}], history)
    assert out['content'] == 'answer' and out['sources'][0]['relevance'] == 0.9
    assert [m['role'] for m in fake.calls[0]['messages']] == ['user', 'assistant', 'user']


def test_api_chat_and_jd_fit(monkeypatch):
    import app as api
    vectors.store_embeddings('a', 'python aws', lambda t: vec(0))
    use(monkeypatch, '{"fit_score": 80}')
    client = api.app.test_client()
    r = client.post('/api/chat', json={'message': 'hi', 'resume_id': 'a'})
    assert r.status_code == 200 and r.get_json()['sources']
    r = client.post('/api/jd-fit', json={'jd_text': 'word ' * 25, 'resume_id': 'a'})
    assert r.get_json() == {'fit_score': 80}
    assert client.get('/api/health').get_json()['architecture']['vector_db'] == 'Qdrant'
