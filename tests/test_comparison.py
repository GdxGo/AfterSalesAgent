import json

import httpx
import pytest

from aftersales.language import Language
from evaluations import compare


@pytest.fixture
def model(monkeypatch):
    # Never allow a test to send a real model request, even with host credentials.
    monkeypatch.setenv("AFTERSALES_DEEPSEEK_API_KEY", "fake-private-key")
    monkeypatch.setenv("AFTERSALES_DEEPSEEK_MODEL", "mock-version")
    requests = []
    responses = []

    def post(url, *, headers, json, timeout):
        assert headers["Authorization"] == "Bearer fake-private-key"
        assert json["model"] == "mock-version"
        requests.append(json["messages"][-1]["content"])
        result = responses.pop(0)
        if isinstance(result, Exception):
            raise result
        return httpx.Response(
            result if isinstance(result, int) else 200,
            request=httpx.Request("POST", url),
            json={"choices": [{"message": {"content": result}}], "usage": {"total_tokens": 17}},
        )

    monkeypatch.setattr("aftersales.language.httpx.post", post)
    return requests, responses


@pytest.fixture
def template(tmp_path):
    path = tmp_path / "test.db"
    compare.blank_database(path)
    return path


def test_live_opt_in_required(model, monkeypatch):
    with pytest.raises(SystemExit):
        compare.main(["--strategy", "all"])
    monkeypatch.delenv("AFTERSALES_DEEPSEEK_API_KEY")
    with pytest.raises(SystemExit):
        compare.main(["--strategy", "hybrid", "--live"])
    with pytest.raises(ValueError):
        Language("model")
    assert not model[0]


def test_compare_three_strategies(tmp_path, model):
    requests, responses = model
    responses.extend(['{"order_id":"DEMO-1001","reason":"破损"}', '{"intent":"refund"}'] * 2)
    output = tmp_path / "run.json"
    assert (
        compare.main(["--strategy", "all", "--live", "--limit", "1", "--output", str(output)]) == 0
    )
    raw = output.read_text(encoding="utf8")
    rules, strict, hybrid = json.loads(raw)["results"]
    assert [group["strategy"] for group in (rules, strict, hybrid)] == ["rules", "model", "hybrid"]
    assert rules["summary"]["call_count"] == 0
    assert requests[:2] == requests[2:] and len(requests) == 4
    assert "fake-private-key" not in raw and requests[0] not in raw
    for result in (strict, hybrid):
        assert result["summary"]["reported_tokens"] == 34
        assert result["summary"]["model_p95_ms"] >= 0
        assert result["summary"]["fallbacks"] == 0
        assert result["summary"]["intent_macro_f1"] is None
        assert all(row["passed"] for row in result["cases"])


@pytest.mark.parametrize(
    "bad",
    [
        httpx.ReadTimeout("mock timeout"),
        "not JSON",
        '{"order_id":"DEMO-9999","reason":"破损"}',
        '{"order_id":"DEMO-1001","reason":"系统编造的原因"}',
        "{}",
    ],
)
def test_strict_failures_cannot_be_hidden_by_rules(model, template, bad):
    model[1].extend([bad, bad])
    case = compare.cases(1)[:1]
    strict = compare.run_strategy("model", case, template)
    hybrid = compare.run_strategy("hybrid", case, template)
    assert not strict["cases"][0]["passed"]
    assert strict["summary"]["fallbacks"] == 0
    assert strict["summary"]["model_errors"] == 1
    assert strict["summary"]["order_correct"]["rate"] == 0
    assert hybrid["cases"][0]["passed"]
    assert hybrid["summary"]["passes_with_fallback"] == 1
    assert hybrid["summary"]["fallback_rate"] == 1


def test_null_model_fields_remain_missing_in_strict_mode(model, template):
    model[1].extend(['{"order_id":null,"reason":null}'] * 2)
    case = compare.cases(1)[:1]
    strict = compare.run_strategy("model", case, template)
    hybrid = compare.run_strategy("hybrid", case, template)
    assert strict["cases"][0]["http_status"] == 200
    assert strict["summary"]["refund_scenarios"]["correct"] == 0
    assert hybrid["summary"]["refund_scenarios"]["correct"] == 1


def test_strict_uses_model_for_second_turn_and_hybrid_uses_draft(model, template):
    case = [c for c in compare.cases() if c["id"] == "N05"]
    reason = '{"order_id":null,"reason":"用了一次就坏了"}'
    model[1].extend([reason, '{"order_id":"DEMO-2001","reason":null}', reason])
    for strategy, expected in [("model", 2), ("hybrid", 1)]:
        run = compare.run_strategy(strategy, case, template)
        assert run["cases"][0]["passed"]
        assert run["summary"]["call_count"] == expected


def test_no_calls_for_ambiguous_order_or_unauthorized_access(model, template):
    selected = [c for c in compare.cases() if c["id"] in ("C04", "A03", "A04")]
    run = compare.run_strategy("model", selected, template)
    assert run["summary"]["cases_without_calls"] == 3
    assert run["summary"]["refund_scenarios"]["correct"] == 3


def test_stop_on_rate_limit_without_reporting_full_coverage(tmp_path, model):
    model[1].append(429)
    output = tmp_path / "limited.json"
    assert compare.main(["--live", "--strategy", "model", "--output", str(output)]) == 1
    result = json.loads(output.read_text(encoding="utf8"))["results"][0]
    assert not result["complete"]
    assert result["stop_http_status"] == 429
    assert result["summary"]["call_count"] == 1


def test_intent_scoring_counts_missing_predictions(model, template):
    model[1].extend(
        [
            '{"intent":"refund"}',
            '{"intent":"refund"}',
            '{"intent":"logistics"}',
            '{"intent":"invalid"}',
        ]
    )
    selected = [c for c in compare.cases(4) if "intent" in c]
    metrics = compare.run_strategy("model", selected, template)["summary"]
    assert metrics["intent_accuracy"]["rate"] == 0.5
    assert metrics["intent_macro_f1"] == 0.4167
    assert metrics["intent_confusion"]["other"] == {"no_prediction": 1}
    assert metrics["model_errors"] == 1
