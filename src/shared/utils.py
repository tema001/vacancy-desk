import re
from collections.abc import Sequence
from datetime import datetime
from enum import IntEnum
from typing import Any, cast
from zoneinfo import ZoneInfo

from langfuse import propagate_attributes
from openai.types.responses import ResponseInputParam, ResponseTextConfigParam
from openai.types.shared_params.reasoning import Reasoning

from src.shared.resources import resources

JSON_TEXT: ResponseTextConfigParam = {'format': {'type': 'json_object'}}
LOW_REASONING: Reasoning = {'effort': 'low'}


def dt_now() -> datetime:
    tz = resources.config['app']['time_zone']
    return datetime.now(ZoneInfo(tz))


def enum_name(value: Any) -> str | None:
    if isinstance(value, IntEnum):
        return value.name
    return None


def normalize_skill_name(name: str) -> str:
    return re.sub(r'[/_.\-]+', ' ', name.lower()).strip()


def openai_input(compiled: object) -> str | ResponseInputParam:
    if isinstance(compiled, str):
        return compiled
    if isinstance(compiled, list):
        return cast(ResponseInputParam, compiled)
    raise TypeError(f'unexpected compiled prompt: {type(compiled).__name__}')


async def embed_texts(texts: Sequence[str], trace_name: str) -> dict[int, list[float]]:
    # index of the text -> its embedding
    model = resources.config['llm']['embedding_model']
    with propagate_attributes(trace_name=trace_name):
        resp = await resources.llm.embeddings.create(
            model=model,
            input=list(texts),
            dimensions=1536,
        )
    by_index = {item.index: item.embedding for item in resp.data}
    if len(by_index) != len(texts):
        raise RuntimeError(f'Embedding {trace_name}. Unexpected embedding count!')
    return by_index
