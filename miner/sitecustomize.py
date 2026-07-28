"""Serve-side hidden-states trim — put this folder on the sglang serve's PYTHONPATH.

The proof needs the final hidden state of each generated token plus the one
prefill row that samples output token 0. Stock sglang returns the whole prefill
block, and re-attaches the full accumulated block on every stream step. Both
wraps below are in memory; nothing on disk is modified.

NEVER on a validator serve — the recompute reads the full prefill block.

Supports:
  - sglang 0.5.12.post1 (scheduler_output_processor_mixin)
  - sglang 0.5.16+     (scheduler_components.batch_result_processor)
"""
import sys


class _LastRowProxy:
    """Slice `t[a:b]` (one request's prompt rows) returns only the last row."""

    __slots__ = ("_t",)

    def __init__(self, t):
        self._t = t

    def __getitem__(self, k):
        if isinstance(k, slice) and k.step is None and k.stop is not None:
            # Clamp to the tensor end first: under chunked prefill it holds only
            # the last chunk's rows, fewer than prompt_len.
            stop = min(k.stop, self._t.shape[0])
            start = max(stop - 1, 0 if k.start is None else k.start)
            return self._t[start:stop]
        return self._t[k]

    def __getattr__(self, name):
        return getattr(self._t, name)

    def __len__(self):
        return len(self._t)


def _wrap_prefill(cls, method_name="process_batch_result_prefill"):
    orig = getattr(cls, method_name)

    def wrapped(self, *args, **kwargs):
        for a in list(args) + list(kwargs.values()):
            lo = getattr(a, "logits_output", None)
            hs = getattr(lo, "hidden_states", None) if lo is not None else None
            if hs is not None and not isinstance(hs, _LastRowProxy):
                lo.hidden_states = _LastRowProxy(hs)
        return orig(self, *args, **kwargs)

    setattr(cls, method_name, wrapped)


def _install_skip_prefill():
    # sglang ≥0.5.16
    try:
        from sglang.srt.managers.scheduler_components.batch_result_processor import (
            SchedulerBatchResultProcessor as Cls,
        )
        _wrap_prefill(Cls)
        return "SchedulerBatchResultProcessor"
    except ImportError:
        pass

    # sglang 0.5.12-class
    from sglang.srt.managers import scheduler_output_processor_mixin as M
    _wrap_prefill(M.SchedulerOutputProcessorMixin)
    return "SchedulerOutputProcessorMixin"


def _blank_unfinished(hs, fr):
    if hs and fr and len(hs) == len(fr):
        return [h if f is not None else [] for h, f in zip(hs, fr)]
    return hs


def _install_only_last_hidden():
    # sglang ≥0.5.16: msgspec BatchTokenIDOutput — blank in stream accumulator.
    try:
        from sglang.srt.managers.scheduler_components.output_streamer import (
            _GenerationStreamAccumulator as Acc,
        )
        orig = Acc.to_payload

        def wrapped_to_payload(self, *args, **kwargs):
            self.output_hidden_states = _blank_unfinished(
                self.output_hidden_states, self.finished_reasons
            )
            return orig(self, *args, **kwargs)

        Acc.to_payload = wrapped_to_payload
        return "_GenerationStreamAccumulator.to_payload"
    except ImportError:
        pass

    # sglang 0.5.12-class: plain __init__ on BatchTokenIDOutput / BatchTokenIDOut
    from sglang.srt.managers import io_struct as IO

    cls = getattr(IO, "BatchTokenIDOutput", None) or IO.BatchTokenIDOut
    orig_init = cls.__init__

    def wrapped_init(self, *args, **kwargs):
        orig_init(self, *args, **kwargs)
        hs = getattr(self, "output_hidden_states", None)
        fr = getattr(self, "finished_reasons", None)
        if hs and fr and len(hs) == len(fr):
            self.output_hidden_states = _blank_unfinished(hs, fr)

    cls.__init__ = wrapped_init
    return cls.__name__


try:
    prefill_hook = _install_skip_prefill()
    stream_hook = _install_only_last_hidden()
    print(
        f"[engy] hidden-states trim armed "
        f"(prefill={prefill_hook}, stream={stream_hook})",
        flush=True,
    )
except Exception as e:  # never break interpreter startup
    print(f"[engy] hidden-states trim not armed: {e!r}", file=sys.stderr)
