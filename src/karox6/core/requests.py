"""One request to the model: what goes into it, how it is sent, what it cost."""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from karox6.core import events as ev
from karox6.core.config import SessionConfig as SessionConfig  # noqa: PLC0414
from karox6.core.messages import (
    Message,
)
from karox6.core.pictures import _tool_pictures, _without_images
from karox6.core.turn import CallTiming
from karox6.effort import (
    UNIVERSAL_EFFORTS,
    EffortFamily,
    configured_efforts,
    default_effort,
    family_for_model,
)
from karox6.providers.base import (
    Delta,
    ModelRequest,
    ModelResponse,
    ProviderError,
    ToolSpec,
    complete_with_retry,
)
from karox6.tools.base import (
    Tool,
)

if TYPE_CHECKING:
    from karox6.core.session import Session

WARM_EVERY_S = 270.0  # a cache entry of Claude lives 300 s


MAX_WARM = 12  # about an hour


# Asked for after a reply that was all reasoning: one step lower than the configured effort.
EASIER_EFFORT = {"max": "high", "xhigh": "high", "high": "medium", "medium": "low"}


# A request refused for a tool in it: Anthropic "tools.12.custom.input_schema: ...", OpenAI
# "Invalid schema for function 'x'", Gemini "...function_declarations[3]...", or nothing but
# "Request contains an invalid argument."
_TOOL_REFUSED = re.compile(
    r"input_schema|function_declarations|functionDeclarations|schema for function"
    r"|\btools?\b[^a-z]{0,20}(?:\d|function|custom|param)|contains an invalid argument",
    re.IGNORECASE,
)


_TOOL_NUMBER = re.compile(r"(?:tools\.|(?:function_declarations|functionDeclarations)\[)(\d+)")


# Long to describe and rarely used: told in a sentence, in full when called without arguments.
BRIEF = {
    "desktop": "Use apps on the user's Windows desktop: read a window, click, type.",
    "browser": "Use a real web browser: open a page, read it, click, type, run checks in it.",
    "page_screenshot": "Look at a web page: a screenshot and the errors of its console.",
}


HOW = " Call it without arguments first: the answer says how it is used."


def _has_pages(workspace: Path) -> bool:
    """A folder where web pages are likely the work: an empty one, or with a page on top."""
    try:
        names = [p.name for p in workspace.iterdir() if not p.name.startswith(".")]
    except OSError:
        return True
    return not names or any(n == "package.json" or n.endswith((".html", ".htm")) for n in names)


class Requests:
    def __init__(self, session: Session) -> None:
        self.session = session
        self._loose: set[str] = set()  # their schema is told in words (tool_refused)
        self.brief = {"desktop"} if _has_pages(self.session.workspace) else set(BRIEF)
        self.warmer: asyncio.Task[None] | None = None  # keeps the prompt cache (_keep_warm)
        self.effort: str | None = None  # eased reasoning effort after an all-thinking cut
        self._stand_in: tuple[str, str] | None = None  # (configured model, the one asked instead)

    async def send(
        self,
        step: int,
        started: float,
        emit: Callable[[ev.Event], None],
    ) -> ModelResponse | None:
        request = self.build()
        self._keep_warm(step, request, emit)
        timing = CallTiming()

        def on_delta(delta: Delta) -> None:
            timing.delta()
            if self.session.config.stream_deltas:
                emit(
                    ev.TextDelta(delta.text)
                    if delta.kind == "text"
                    else ev.ReasoningDelta(delta.text)
                )

        def on_retry(attempt: int, delay: float, exc: ProviderError) -> None:
            timing.retry(delay)
            self.account_failed(step, exc, emit)
            emit(ev.Retry(attempt=attempt, delay_s=round(delay, 2), error=str(exc)))

        call = complete_with_retry(
            self.session.provider, request, on_delta, self.session.config.retry, on_retry=on_retry
        )
        try:
            if self.session.config.max_seconds is None:
                response = await call
            else:
                remaining = self.session.config.max_seconds - (time.monotonic() - started)
                response = await asyncio.wait_for(call, max(remaining, 1.0))
        except TimeoutError:
            return None
        except ProviderError as exc:
            self.account_failed(step, exc, emit)
            raise
        self.account(step, response, emit, timing=timing)
        return response

    def account_failed(
        self, step: int, exc: ProviderError, emit: Callable[[ev.Event], None]
    ) -> None:
        """An empty reply is paid for like any other (its thinking may be long)."""
        if exc.usage is not None:
            nothing = ModelResponse(Message("assistant", ""), exc.usage, "empty")
            self.account(step, nothing, emit, measures_context=False)

    def _keep_warm(
        self, step: int, request: ModelRequest, emit: Callable[[ev.Event], None]
    ) -> None:
        """Until the next request, keep the provider's cache of this one alive: Claude's
        lives five minutes from the start of a request, and after a longer reply or
        command the whole conversation was written to it again (3.4 % of the price of 81
        recorded Sonnet sessions; the reads that prevent it cost 0.2 %)."""
        self.cool_down()
        ask = getattr(self.session.provider, "keep_warm", None)
        if ask is None or request.pauses:
            return

        async def warm() -> None:
            for _ in range(MAX_WARM):
                await asyncio.sleep(WARM_EVERY_S)
                usage = await ask(request)
                if usage is None:
                    return
                kept = ModelResponse(Message("assistant", ""), usage, "keep_warm")
                self.account(step, kept, emit, measures_context=False)
                if usage.cached_tokens < usage.input_tokens // 2:
                    return  # it was not in the cache: this server keeps none, or not as long

        self.warmer = asyncio.create_task(warm())

    def cool_down(self) -> None:
        if self.warmer is not None:
            self.warmer.cancel()
            self.warmer = None

    def account(
        self,
        step: int,
        response: ModelResponse,
        emit: Callable[[ev.Event], None],
        *,
        measures_context: bool = True,
        timing: CallTiming | None = None,
    ) -> None:
        usage = response.usage
        times = timing.done() if timing is not None else {}
        usage.requests = max(usage.requests, 1)
        self.session.usage.add(usage)
        cost = self.session.config.price.cost(usage) if self.session.config.price else None
        if cost is not None:
            self.session.cost_usd += cost
        if measures_context:
            # A summary call sends only part of the history: its input size is not the
            # conversation's. The reply itself is counted when it is appended.
            self.session.context.input_tokens = usage.input_tokens
            self.session.context.cached_tokens = usage.cached_tokens
            self.session.context.chars_since = 0
        self.session.store.append(
            "usage",
            step=step,
            usage=usage.to_dict(),
            cost_usd=cost,
            finish_reason=response.finish_reason,
            **times,
            **({"provider": response.provider_notes} if response.provider_notes else {}),
        )
        emit(
            ev.UsageUpdate(
                step=step,
                usage=usage.to_dict(),
                total=self.session.usage.to_dict(),
                cost_usd=round(cost, 6) if cost is not None else None,
                total_cost_usd=round(self.session.cost_usd, 6)
                if self.session.config.price
                else None,
                finish_reason=response.finish_reason or "",
                flagged=response.flagged,
                **times,
            )
        )

    def wire(self, messages: list[Message]) -> list[Message]:
        """The conversation as it is sent: replayed reasoning, and pictures only as many
        as go (none for a blind model, the newest otherwise, tool pictures after their
        results). Pictures from tool results go to every model not known to refuse them:
        a provider that refuses is remembered (unsupported) and the request goes
        again without them, while withholding them blinds a model that sees."""
        messages = self._replay_view(messages)
        if self.session.model().vision is False:
            return _without_images(messages)
        return _tool_pictures(self.session.pictures.recent(messages))

    def _effort_family(self) -> EffortFamily | None:
        base_url = getattr(self.session.provider, "base_url", None)
        return family_for_model(self.session.config.model, base_url)

    def _effort_is_canonical(self, effort: str) -> bool:
        configured = configured_efforts(
            self.session.config.model_efforts, self.session.config.model
        )
        if configured is not None:
            return effort in configured
        family = self._effort_family()
        if family is None:
            return True
        return effort in family.native_levels or family.mapping.get(effort) == effort

    def build(self) -> ModelRequest:
        messages = self.wire(self.session.messages)
        effort = self.effort or self.session.config.reasoning_effort
        model = self._asked_model()
        if model != self.session.config.model and not effort:
            # the stand-in's own default may be another one: keep what the user had
            usual = default_effort(
                self.session.config.model, getattr(self.session.provider, "base_url", None)
            )
            effort = usual if usual != "default" else None
        return ModelRequest(
            model=model,
            system=self.session.system_prompt,
            messages=messages,
            tools=[self._tool_spec(t) for t in self.session.tools],
            max_output_tokens=self.session.config.max_output_tokens,
            temperature=self.session.config.temperature,
            reasoning_effort=effort,
            extra_body=dict(self.session.config.extra_body),
            effort_is_canonical=self._effort_is_canonical(effort) if effort else True,
            pauses=self.session.config.chat,
            cache_key=self.session.session_id,
        )

    def _tool_spec(self, tool: Tool) -> ToolSpec:
        if tool.name in self.brief:
            return ToolSpec(tool.name, BRIEF[tool.name] + HOW, {"type": "object", "properties": {}})
        if tool.name not in self._loose:
            return ToolSpec(tool.name, tool.description, tool.parameters)
        schema = json.dumps(tool.parameters, ensure_ascii=False, separators=(",", ":"))[:4_000]
        about = f"{tool.description[:2_000]}\nIts arguments, as JSON Schema: {schema}"
        return ToolSpec(tool.name, about, {"type": "object", "properties": {}})

    def _asked_model(self) -> str:
        """The configured model, or its stand-in once it declined this conversation."""
        if self._stand_in and self._stand_in[0] == self.session.config.model:
            return self._stand_in[1]
        return self.session.config.model

    def use_stand_in(self, emit: Callable[[ev.Event], None]) -> bool:
        """A safeguard of the model declined the request (Claude 5.5 and later do so for
        some harmless biology and security work): go on with the model its maker names for
        that, for the rest of the session, instead of ending the run without an answer."""
        declined = self._asked_model()
        stand_in = getattr(self.session.provider, "stand_in", None)
        model = stand_in(declined) if callable(stand_in) else None
        if not model:
            return False
        self._stand_in = (self.session.config.model, model)
        emit(
            ev.Notice(
                kind="stand_in",
                text=f"{declined} declined this request (a safeguard of the provider): "
                f"going on with {model}",
            )
        )
        return True

    def ease_effort(self, emit: Callable[[ev.Event], None]) -> None:
        """After a reply that spent the whole output limit on reasoning: ask for one step
        less effort until a reply comes through. Only when an effort is configured (the
        provider then accepts the field); a gateway that pins the effort ignores it."""
        effort = self.effort or self.session.config.reasoning_effort or ""
        family = self._effort_family()
        configured = configured_efforts(
            self.session.config.model_efforts, self.session.config.model
        )
        easier = None
        if configured is not None:
            if effort in configured:
                index = configured.index(effort)
                if index:
                    easier = configured[index - 1]
        elif family is None:
            easier = EASIER_EFFORT.get(effort)
        else:
            native = effort
            if native not in family.native_levels and native in UNIVERSAL_EFFORTS:
                native = family.mapping[native]
            if native in family.native_levels:
                index = family.native_levels.index(native)
                if index:
                    easier = family.native_levels[index - 1]
        if easier is not None:
            self.effort = easier
            emit(
                ev.Notice(
                    kind="effort",
                    text=f"reasoning effort {easier} until a reply fits",
                )
            )

    def _replay_view(self, messages: list[Message]) -> list[Message]:
        """Drop reasoning the provider should not see again (``replay_reasoning`` policy)."""
        mode = self.session.config.replay_reasoning
        if mode == "all":
            return list(messages)
        boundary = len(messages) if mode == "none" else 0
        if mode == "turn":
            for i in range(len(messages) - 1, -1, -1):
                m = messages[i]
                if m.role == "user" and not m.meta.get("kind"):
                    boundary = i
                    break
        return [
            replace(m, reasoning=None)
            if m.role == "assistant" and m.reasoning and i < boundary
            else m
            for i, m in enumerate(messages)
        ]

    def tool_refused(self, exc: ProviderError, emit: Callable[[ev.Event], None]) -> bool:
        """The provider refused the arguments' schema of an MCP tool. It would refuse every
        request with it, so that schema goes into the description instead: of the tools the
        error names, or of all when it names none (or did before)."""
        mcp = [t.name for t in self.session.tools if t.name.startswith("mcp__")]
        left = [name for name in mcp if name not in self._loose]
        said = str(exc.args[0])
        if exc.code != "bad_request" or not left or not _TOOL_REFUSED.search(said):
            return False
        numbers = [int(n) for n in _TOOL_NUMBER.findall(said)]
        named = {self.session.tools[n].name for n in numbers if n < len(self.session.tools)}
        named |= {name for name in left if re.search(rf"\b{re.escape(name)}\b", said)}
        chosen = [name for name in left if name in named] or left
        if self._loose:
            chosen = left
        self._loose.update(chosen)
        which = ", ".join(chosen[:5]) + (f" and {len(chosen) - 5} more" if chosen[5:] else "")
        emit(
            ev.Notice(
                kind="tool_schema",
                text=f"the provider refused the argument schema of {which} ({said[:200]}): "
                "sent as text",
            )
        )
        return True
