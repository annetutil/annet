from __future__ import annotations

import time
from contextlib import AbstractContextManager
from types import TracebackType
from typing import Any

from annet import tracing
from annet.tracing import tracing_connector
from annet.types import GeneratorPartialRunArgs, GeneratorPerf

from .base import BaseGenerator


class GeneratorPerfMesurer:
    def __init__(
        self,
        gen: BaseGenerator,
        run_args: GeneratorPartialRunArgs | None = None,
        trace_min_duration: tracing.MinDurationT = None,
    ):
        self._gen = gen
        self._run_args = run_args

        self._start_time: float = 0.0
        self._span_ctx: AbstractContextManager[Any] | None = None
        self._span: Any = None
        self._trace_min_duration = trace_min_duration

        self.last_result: GeneratorPerf | None = None

    def start(self) -> None:
        self.last_result = None

        self._span_ctx = tracing_connector.get().start_as_current_span(
            "gen:call",
            tracer_name=self._gen.get_source_class().__module__,
            min_duration=self._trace_min_duration,
        )
        self._span = self._span_ctx.__enter__()  # pylint: disable=unnecessary-dunder-call

        if self._span:
            self._span.set_attributes({"generator.class": self._gen.get_name()})
            if self._run_args:
                tracing_connector.get().set_device_attributes(
                    self._span,
                    self._run_args.device,
                )

        self._start_time = time.monotonic()

    def finish(
        self,
        exc_type: type[BaseException] | None = None,
        exc_val: BaseException | None = None,
        exc_tb: TracebackType | None = None,
    ) -> GeneratorPerf:
        total = time.monotonic() - self._start_time
        assert self._span_ctx is not None
        self._span_ctx.__exit__(exc_type, exc_val, exc_tb)
        rt = self._gen.storage.flush_perf()

        meta: dict[str, Any] = {}
        if tracing_connector.get().enabled:
            span_context = self._span.get_span_context()
            meta = {
                "span": {
                    "trace_id": str(span_context.trace_id),
                    "span_id": str(span_context.span_id),
                },
            }

        self.last_result = GeneratorPerf(total=total, rt=rt, meta=meta)
        return self.last_result

    def __enter__(self) -> GeneratorPerfMesurer:
        self.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.finish(exc_type, exc_val, exc_tb)
