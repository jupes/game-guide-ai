"""Local content tracing is scoped to explicit answer evaluations."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest
from langchain_core.globals import get_debug, set_debug
from langchain_core.runnables import RunnableLambda
from langchain_core.runnables.config import var_child_runnable_config
from langchain_core.tracers.context import collect_runs, tracing_v2_callback_var
from langsmith import get_tracing_context, tracing_context

from service.rag import RagService
from service.tracing import (
    build_trace_config,
    local_evaluation_tracing,
    private_model_tracing,
    service_version,
    trace_metadata,
    tracing_enabled,
)


def test_tracing_disabled_by_default(monkeypatch):
    monkeypatch.delenv("RAG_TRACING", raising=False)
    assert tracing_enabled() is False
    # Disabled -> empty config -> graph.invoke runs with no callbacks.
    assert build_trace_config(model="gpt-4o-mini", mode="sage") == {}


def test_tracing_enabled_flag(monkeypatch):
    for val in ("1", "true", "YES", "on"):
        monkeypatch.setenv("RAG_TRACING", val)
        assert tracing_enabled() is True
    monkeypatch.setenv("RAG_TRACING", "0")
    assert tracing_enabled() is False


def test_trace_metadata_tags():
    md = trace_metadata(model="gpt-4o-mini", mode="sage", version="abc123")
    assert md["model"] == "gpt-4o-mini"
    assert md["mode"] == "sage"
    assert md["service_version"] == "abc123"
    assert "mode:sage" in md["langfuse_tags"]


def test_service_version_prefers_env(monkeypatch):
    monkeypatch.setenv("SERVICE_VERSION", "deadbeef")
    assert service_version() == "deadbeef"


def test_service_version_git_lookup_runs_once(monkeypatch):
    """The git-SHA fallback is cached: build_trace_config calls service_version
    per request when tracing is on, and a subprocess per /chat is pure overhead."""
    import service.tracing as tracing

    calls = {"n": 0}

    def _fake_check_output(*args, **kwargs):
        calls["n"] += 1
        return "abc1234\n"

    monkeypatch.delenv("SERVICE_VERSION", raising=False)
    monkeypatch.setattr(tracing, "_VERSION_CACHE", None)
    monkeypatch.setattr(tracing.subprocess, "check_output", _fake_check_output)
    assert tracing.service_version() == "abc1234"
    assert tracing.service_version() == "abc1234"
    assert calls["n"] == 1


@pytest.mark.parametrize(("metric_flag", "content_flag", "deployed", "client", "allowed"), [
    ("1", "on", None, True, True),
    ("1", "1", None, False, False),
    ("1", "", None, True, False),
    ("0", "1", None, True, False),
    ("1", "1", "", True, False),
    ("1", "1", "test-service", True, False),
])
def test_content_trace_requires_each_local_opt_in(
    monkeypatch, metric_flag, content_flag, deployed, client, allowed,
):
    calls = []
    monkeypatch.setattr("langfuse.langchain.CallbackHandler", lambda: calls.append(1) or object())
    monkeypatch.setenv("RAG_TRACING", metric_flag)
    monkeypatch.setenv("RAG_TRACE_FULL_CONTENT", content_flag)
    if deployed is None:
        monkeypatch.delenv("K_SERVICE", raising=False)
    else:
        monkeypatch.setenv("K_SERVICE", deployed)
    with local_evaluation_tracing(has_score_client=client):
        cfg = build_trace_config(model="gpt-4o-mini", mode="gm", version="v1")
        # Another request on this process cannot inherit local eval permission.
        with ThreadPoolExecutor(max_workers=1) as worker:
            assert worker.submit(build_trace_config, model="m", mode="gm").result() == {}
    assert build_trace_config(model="m", mode="gm") == {}
    if not allowed:
        assert calls == [] and cfg == {}
        return
    assert calls == [1]
    assert cfg["metadata"]["model"] == "gpt-4o-mini"
    assert cfg["metadata"]["mode"] == "gm"
    assert cfg["metadata"]["service_version"] == "v1"
    assert isinstance(cfg.get("callbacks"), list) and len(cfg["callbacks"]) == 1


def test_private_model_scope_detaches_ambient_recorders_even_on_error(monkeypatch):
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    runnable = RunnableLambda(lambda value: value)
    with tracing_context(enabled="local"), collect_runs() as runs:
        child = var_child_runnable_config.set({"callbacks": [runs], "metadata": {"source": "outer"}})
        tracer = tracing_v2_callback_var.set(runs)
        try:
            with pytest.raises(ValueError, match="synthetic failure"), private_model_tracing():
                assert get_tracing_context()["enabled"] is False
                assert tracing_v2_callback_var.get() is None
                assert runnable.invoke("synthetic private input") == "synthetic private input"
                raise ValueError("synthetic failure")
            assert runs.traced_runs == []
            assert get_tracing_context()["enabled"] == "local"
            assert var_child_runnable_config.get()["callbacks"] == [runs]
            assert tracing_v2_callback_var.get() is runs
        finally:
            tracing_v2_callback_var.reset(tracer)
            var_child_runnable_config.reset(child)


def test_callback_initialization_warning_contains_no_exception_data(monkeypatch, caplog):
    def fail():
        raise RuntimeError("synthetic private setting")

    monkeypatch.setattr("langfuse.langchain.CallbackHandler", fail)
    monkeypatch.setenv("RAG_TRACING", "1")
    monkeypatch.setenv("RAG_TRACE_FULL_CONTENT", "1")
    monkeypatch.delenv("K_SERVICE", raising=False)
    with local_evaluation_tracing(has_score_client=True):
        assert "callbacks" not in build_trace_config(model="m", mode="gm", version="v1")
    assert "unavailable" in caplog.text
    assert "synthetic private setting" not in caplog.text


def test_global_debug_refuses_before_compiling_a_private_chat(monkeypatch, caplog, capsys):
    monkeypatch.setenv("K_SERVICE", "example")
    monkeypatch.setenv("RAG_TRACING", "1")
    monkeypatch.setenv("RAG_TRACE_FULL_CONTENT", "1")
    service = RagService(retriever=object())
    monkeypatch.setattr(service, "_compiled_graph", lambda: pytest.fail("Private graph compiled"))
    prompt = "synthetic private chat"
    previous = get_debug()
    try:
        set_debug(True)
        with tracing_context(enabled="local"):
            with pytest.raises(RuntimeError, match=r"set_debug\(False\)"):
                service.answer(prompt)
            assert get_tracing_context()["enabled"] == "local"
        assert get_debug() is True
        assert "Disable LangChain process-wide debug" in caplog.text
        out, err = capsys.readouterr()
        assert prompt not in caplog.text + out + err
    finally:
        set_debug(previous)
