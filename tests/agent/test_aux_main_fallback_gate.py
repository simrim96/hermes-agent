"""LOCAL PATCH: ``auxiliary.<task>.main_fallback: false`` keeps an aux task off every main-agent route.

Use case: profile ``claude`` (main = Opus) must never summarize with Opus when the aux summarizer fails.
Default/unset stays upstream behaviour (main fallback allowed).
"""

from unittest.mock import MagicMock, patch

import agent.conversation_loop  # noqa: F401 -- preload: the compressor lazy-imports it; first import reads real ~/.hermes (home I/O guard)
from agent import auxiliary_client as ac
from agent.auxiliary_task_config import task_allows_main_fallback
from agent.context_compressor import ContextCompressor


def _cfg(value):
    return patch("agent.auxiliary_task_config._get_auxiliary_task_config", return_value={"main_fallback": value})


def test_default_and_true_values_allow_main_fallback():
    with patch("agent.auxiliary_task_config._get_auxiliary_task_config", return_value={}):
        assert task_allows_main_fallback("compression") is True
    assert task_allows_main_fallback(None) is True
    for value in (True, "true", "yes", None):
        with _cfg(value):
            assert task_allows_main_fallback("compression") is True


def test_false_values_disable_main_fallback():
    for value in (False, "false", "False", "off", "0", "no"):
        with _cfg(value):
            assert task_allows_main_fallback("compression") is False


def test_config_read_error_keeps_upstream_default():
    with patch("agent.auxiliary_task_config._get_auxiliary_task_config", side_effect=RuntimeError("boom")):
        assert task_allows_main_fallback("compression") is True


def test_aux_main_routes_short_circuit_when_disabled():
    read_main = MagicMock(return_value="anthropic")
    chain = MagicMock(return_value=[{"provider": "anthropic", "model": "claude-opus-5-5"}])
    with _cfg(False), patch.object(ac, "_read_main_provider", read_main), \
            patch("hermes_cli.fallback_config.get_fallback_chain", chain):
        assert ac._try_main_agent_model_fallback("remote-strata", task="compression") == (None, None, "")
        assert ac._try_main_fallback_chain("compression", "remote-strata") == (None, None, "")
        assert ac._try_payment_fallback("remote-strata", task="compression") == (None, None, "")
    read_main.assert_not_called()
    chain.assert_not_called()


def _compressor():
    with patch("agent.context_compressor.get_model_context_length", return_value=100000):
        return ContextCompressor(
            model="main-model", provider="main-provider", quiet_mode=True,
            base_url="https://main.example/v1", api_key="***",
            summary_model_override="aux-summarizer",
        )


def _access_error():
    error = Exception("Error code: 403 - model is not available in the current token plan")
    error.status_code = 403
    return error


def test_compressor_skips_main_model_retry_when_disabled():
    ok = MagicMock()
    ok.choices = [MagicMock()]
    ok.choices[0].message.content = "summary via main model"
    compressor = _compressor()
    with _cfg(False), patch("agent.context_compressor.call_llm", side_effect=[_access_error(), ok]) as mock_call:
        summary = compressor._generate_summary([
            {"role": "user", "content": "do something"}, {"role": "assistant", "content": "ok"},
        ])
    assert mock_call.call_count == 1
    assert not summary or "summary via main model" not in summary
    assert not getattr(compressor, "_summary_model_fallen_back", False)
