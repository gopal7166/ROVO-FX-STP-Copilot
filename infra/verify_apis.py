import os

from dotenv import load_dotenv

load_dotenv()


def check_google() -> None:
    key = os.getenv("GOOGLE_API_KEY", "").strip()
    if not key:
        print("Google Gemini   : MISSING (set GOOGLE_API_KEY in .env)")
        return

    from google import genai
    from google.genai import types

    client = genai.Client(api_key=key)

    emb = client.models.embed_content(
        model="gemini-embedding-001",
        contents="FX SSI mismatch runbook",
        config=types.EmbedContentConfig(task_type="RETRIEVAL_QUERY"),
    )
    dim = len(emb.embeddings[0].values)

    llm_model = "gemini-3.8-flash"
    try:
        resp = client.models.generate_content(model=llm_model, contents="Reply with OK")
    except Exception:
        llm_model = "gemini-3.5-flash-lite"
        resp = client.models.generate_content(model=llm_model, contents="Reply with OK")

    print(f"Google Gemini   : OK | embed=gemini-embedding-001 ({dim}d) | llm={llm_model} -> {resp.text.strip()!r}")


def check_groq() -> None:
    key = os.getenv("GROQ_API_KEY", "").strip()
    if not key:
        print("Groq            : MISSING (set GROQ_API_KEY in .env)")
        return

    from groq import Groq

    client = Groq(api_key=key)
    model = "openai/gpt-oss-20b"
    resp = client.chat.completions.create(
        model=model,
        messages=[{"role": "user", "content": "Reply with OK"}],
        reasoning_effort="low",
        max_completion_tokens=128,
    )
    text = (resp.choices[0].message.content or "").strip()
    print(f"Groq            : OK | model={model} -> {text!r}")

def check_langsmith() -> None:
    key = os.getenv("LANGSMITH_API_KEY", "").strip()
    if not key:
        print("LangSmith       : SKIPPED (optional — LANGSMITH_API_KEY empty)")
        return

    from langsmith import Client

    client = Client(api_key=key)
    next(iter(client.list_projects(limit=1)), None)
    print("LangSmith       : OK | authenticated")


def check_openai() -> None:
    key = os.getenv("OPENAI_API_KEY", "").strip()
    if not key:
        print("OpenAI          : SKIPPED (optional — OPENAI_API_KEY empty)")
        return

    from openai import OpenAI

    client = OpenAI(api_key=key)
    first_model = next(iter(client.models.list()), None)
    print(f"OpenAI          : OK | authenticated (sample={getattr(first_model, 'id', 'n/a')})")


def main() -> None:
    for fn in (check_google, check_groq, check_langsmith, check_openai):
        try:
            fn()
        except Exception as exc:
            print(f"{fn.__name__:15s} : FAIL -> {type(exc).__name__}: {exc}")


if __name__ == "__main__":
    main()