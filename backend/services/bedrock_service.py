"""
AWS Bedrock Service — LLM + Embeddings
Replaces OpenAI. Uses IAM auth (no API key).

Models used:
  LLM:        amazon.nova-lite-v1:0
  Embeddings: amazon.titan-embed-text-v2:0

In production (ECS), credentials come from the ECS Task Role
via IMDS — boto3 picks them up automatically. No keys in env.
"""

import os
import json
import boto3

AWS_REGION = os.getenv('AWS_REGION', 'us-east-1')
LLM_MODEL = os.getenv('BEDROCK_LLM_MODEL', 'amazon.nova-lite-v1:0')
EMBED_MODEL = os.getenv('BEDROCK_EMBEDDING_MODEL', 'amazon.titan-embed-text-v2:0')


def _bedrock_client():
    """Return a Bedrock runtime client.
    Credentials: IAM task role in ECS, ~/.aws/credentials locally.
    """
    return boto3.client('bedrock-runtime', region_name=AWS_REGION)


def invoke_llm(messages: list, max_tokens: int, temperature: float, system: str = None) -> dict:
    """
    Call the configured Bedrock LLM (Amazon Nova by default) with the Converse API.
    messages: [{"role": "user"|"assistant", "content": "text"}, ...]
    """
    request = {
        "modelId": LLM_MODEL,
        "messages": [
            {"role": m["role"], "content": [{"text": m["content"]}]}
            for m in messages
        ],
        "inferenceConfig": {"maxTokens": max_tokens, "temperature": temperature},
    }
    if system:
        request["system"] = [{"text": system}]
    response = _bedrock_client().converse(**request)
    blocks = response["output"]["message"]["content"]
    return {
        "text": "".join(b.get("text", "") for b in blocks),
        "usage": response.get("usage", {}),
    }


def extract_json(content: str) -> dict:
    """Parse the JSON object in a reply, ignoring code fences or extra prose."""
    start, end = content.find('{'), content.rfind('}') + 1
    if start == -1 or end <= start:
        raise ValueError("Model response did not contain a JSON object")
    return json.loads(content[start:end])


def _clean_history(history: list, limit: int = 10) -> list:
    """Converse needs turns that start with the user and strictly alternate."""
    cleaned = []
    for turn in history[-limit:]:
        role, content = turn.get("role"), (turn.get("content") or "").strip()
        if role not in ("user", "assistant") or not content:
            continue
        if not cleaned and role != "user":
            continue
        if cleaned and cleaned[-1]["role"] == role:
            cleaned[-1] = {"role": role, "content": cleaned[-1]["content"] + "\n\n" + content}
        else:
            cleaned.append({"role": role, "content": content})
    if cleaned and cleaned[-1]["role"] == "user":
        cleaned.pop()  # the new question is appended as the next user turn
    return cleaned


# ==========================
# EMBEDDINGS
# ==========================
def get_embedding(text: str) -> list[float]:
    """
    Generate a 1024-dim embedding using Amazon Titan Embed Text v2.
    Called by vector_service.py when storing/querying resume chunks.
    """
    client = _bedrock_client()
    body = json.dumps({
        "inputText": text[:8192],      # Titan v2 max input
        "dimensions": 1024,
        "normalize": True
    })
    response = client.invoke_model(
        modelId=EMBED_MODEL,
        contentType='application/json',
        accept='application/json',
        body=body
    )
    result = json.loads(response['body'].read())
    return result['embedding']


# ==========================
# RESUME PARSING
# ==========================
PARSE_PROMPT = """You are an expert resume parser. Extract ALL information from the following resume text and return it as a single JSON object matching EXACTLY this structure:

{
  "personal_info": {
    "name": "", "email": "", "phone": "", "location": "",
    "linkedin": "", "github": "", "portfolio": ""
  },
  "summary": "",
  "experience": [
    { "company": "", "role": "", "duration": "", "years": 0.0, "location": "", "highlights": [] }
  ],
  "education": [
    { "institution": "", "degree": "", "graduation": "", "gpa": "", "honors": "", "specialization": "" }
  ],
  "skills": {
    "programming": [], "frameworks": [], "cloud": [],
    "databases": [], "ml": [], "tools": []
  },
  "certifications": [{ "name": "", "year": "" }],
  "projects": [{ "name": "", "description": "", "tech": [], "link": "" }],
  "achievements": [],
  "scores": {
    "overall": 0, "ats_compatibility": 0, "experience_relevance": 0,
    "skills_match": 0, "education": 0, "presentation": 0,
    "impact_metrics": 0, "keywords": 0, "readability": 0, "completeness": 0
  },
  "strengths": [],
  "improvements": [],
  "keyword_analysis": { "found": [], "missing": [] },
  "career_level": "",
  "recommended_roles": []
}

Score all dimensions from 0–100 based on the resume quality. Return only valid JSON, no explanation."""


def parse_resume_with_llm(raw_text: str) -> dict:
    """Send resume text to Amazon Nova and get structured JSON back."""
    reply = invoke_llm(
        [{"role": "user", "content": f"{PARSE_PROMPT}\n\nResume text:\n{raw_text[:8000]}"}],
        max_tokens=4096,
        temperature=0.1,
    )
    return extract_json(reply["text"])


# ==========================
# CHAT (RAG)
# ==========================
CHAT_SYSTEM_PROMPT = """You are RESU-GENIE, an expert AI career counselor and resume analyst.
You have access to relevant chunks from the candidate's resume (provided as context).
Answer questions accurately using this context. Be specific, cite concrete details.
If information is not in the context, say so clearly.
Format your response using markdown for clarity."""


def chat_with_context(message: str, context_chunks: list, history: list) -> dict:
    """
    Generate a RAG-based response using Amazon Nova.
    context_chunks: retrieved from Qdrant vector search.
    history: previous conversation turns.
    """
    # Build context string
    context = "\n\n---\n\n".join([
        f"[Relevance: {c.get('score', 'N/A')}]\n{c['text']}"
        for c in context_chunks
    ])

    messages = _clean_history(history) + [{
        "role": "user",
        "content": f"Resume Context:\n{context}\n\nQuestion: {message}"
    }]
    reply = invoke_llm(messages, max_tokens=1024, temperature=0.3, system=CHAT_SYSTEM_PROMPT)

    return {
        "content": reply["text"],
        "sources": [
            {"section": c.get("section", "Resume"), "relevance": round(c.get("score", 0), 3)}
            for c in context_chunks[:3]
        ],
        "usage": reply["usage"]
    }
