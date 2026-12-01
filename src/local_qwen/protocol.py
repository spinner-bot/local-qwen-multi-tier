from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


MAX_MESSAGE_CHARS = 200_000


class Message(BaseModel):
    role: Literal["system", "user", "assistant"]
    content: str = Field(max_length=MAX_MESSAGE_CHARS)


class Completion(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    model: str
    messages: list[Message] = Field(min_length=1, max_length=128)
    stream: bool = False
    max_tokens: int = Field(default=1024, gt=0, le=65536)
    temperature: float = Field(default=.7, ge=0, le=2)
    top_p: float = Field(default=1, gt=0, le=1)
    stop: str | list[str] | None = None
    stream_options: dict[Literal["include_usage"], bool] | None = None
    chat_template_kwargs: dict[Literal["enable_thinking"], bool] = Field(
        default_factory=lambda: {"enable_thinking": False})
