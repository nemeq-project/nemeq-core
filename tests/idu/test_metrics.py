"""Тесты формата метрик: типы, лейблы, единицы."""

from __future__ import annotations

from idu.metrics import Metrics


def test_counter_type_and_total_suffix():
    m = Metrics()
    m.inc("nq_idu_llm_requests_total", {"provider": "p", "model": "m", "status": "ok"})
    text = m.render()
    assert "# TYPE nq_idu_llm_requests_total counter" in text
    assert 'nq_idu_llm_requests_total{model="m",provider="p",status="ok"} 1' in text


def test_gauge_not_total():
    m = Metrics()
    m.gauge("nq_idu_llm_in_flight", 1.0)
    text = m.render()
    assert "# TYPE nq_idu_llm_in_flight gauge" in text
    assert "nq_idu_llm_in_flight 1" in text
    assert "nq_idu_llm_in_flight_total" not in text


def test_histogram_has_bucket_sum_count():
    m = Metrics()
    m.observe("nq_idu_llm_duration_seconds", 0.7, {"provider": "p", "model": "m"})
    m.observe("nq_idu_llm_duration_seconds", 3.0, {"provider": "p", "model": "m"})
    text = m.render()
    assert "# TYPE nq_idu_llm_duration_seconds histogram" in text
    assert 'nq_idu_llm_duration_seconds_bucket{le="1",model="m",provider="p"} 1' in text
    assert 'nq_idu_llm_duration_seconds_bucket{le="+Inf",model="m",provider="p"} 2' in text
    assert "nq_idu_llm_duration_seconds_sum" in text
    assert "nq_idu_llm_duration_seconds_count" in text


def test_no_forbidden_labels():
    m = Metrics()
    m.inc("nq_idu_llm_requests_total", {"provider": "p", "model": "m", "status": "ok"})
    text = m.render()
    assert "session_id" not in text
    assert "request_id" not in text


def test_label_values_escaped():
    from idu.metrics import Metrics
    m = Metrics()
    m.inc("nq_idu_llm_requests_total", {"model": 'a"b\nc'})
    text = m.render()
    assert 'a\\"b\\nc' in text
