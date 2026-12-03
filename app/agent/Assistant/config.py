"""Shared Groq model registry for agent workflows."""

import os
from functools import lru_cache
from typing import Literal

from dotenv import load_dotenv
from langchain_groq import ChatGroq

load_dotenv()

ModelTask = Literal["fast", "reasoning"]
DEFAULT_FAST_MODEL = "openai/gpt-oss-120b"
DEFAULT_REASONING_MODEL = "openai/gpt-oss-120b"


@lru_cache(maxsize=2)
def get_model(task: ModelTask = "fast") -> ChatGroq:
    """Create one bounded-timeout model client per configured task."""
    api_key = os.getenv("GROQ_API_KEY")
    if not api_key:
        raise RuntimeError("GROQ_API_KEY is missing from the environment.")

    model_name = os.getenv(
        "GROQ_REASONING_MODEL" if task == "reasoning" else "GROQ_FAST_MODEL",
        DEFAULT_REASONING_MODEL if task == "reasoning" else DEFAULT_FAST_MODEL,
    )
    timeout = float(os.getenv("GROQ_REQUEST_TIMEOUT_SECONDS", "25"))
    if timeout <= 0:
        raise ValueError("GROQ_REQUEST_TIMEOUT_SECONDS must be greater than zero.")
    return ChatGroq(
        model=model_name,
        api_key=api_key,
        temperature=0,
        timeout=timeout,
        max_retries=1,
    )
