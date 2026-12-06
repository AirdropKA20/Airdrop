"""Offline tests: python -m pytest -q polymarket-weather-bot/tests"""
import sys
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import config  # noqa: E402
import execution  # noqa: E402
import main  # noqa: E402
import risk as risk_mod  # noqa: E402
import scanner  # noqa: E402
from probability import bucket_prob  # noqa: E402
from scanner import Book, settlement_ok  # noqa: E402
from telegram_bot import Telegram  # noqa: E402
from weather import c_tenths_to_f, parse_metar  # noqa: E402

METAR_DESC = ("This market will resolve to the temperature range that contains the highest temperature reported "
              "at LaGuardia Airport (KLGA). ... any routine (METAR) observation ... A report whose line begins with SPECI is special ... in tenths of a degree "
              "Celsius ... in whole degrees Fahrenheit ... rounded to the nearest whole degree ... the station's "
              "local time ... https://aviationweather.gov/api/data/metar?ids=KLGA")


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setattr(execution, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr(main, "LOG_FILE", tmp_path / "bot.jsonl")
    monkeypatch.setattr(risk_mod, "STOP_FILE", tmp_path / "STOP")
    return config.Config()


def test_probabilities_and_floor():
    bs = [(None, 49), (50, 51), (52, 53), (54, None)]
    assert abs(sum(bucket_prob(lo, hi, 51.3, 2.0) for lo, hi in bs) - 1) < 1e-9
    assert bucket_prob(None, 49, 51.3, 2.0, floor=52) == 0.0
    assert abs(sum(bucket_prob(lo, hi, 51.3, 2.0, floor=52) for lo, hi in bs) - 1) < 1e-9


def test_metar_rules_match_polymarket_examples():
    assert [c_tenths_to_f(x) for x in (183, 178, 190, -225)] == [65, 64, 66, -8]
    now = datetime(2026, 12, 6, 20, tzinfo=timezone.utc)
    assert parse_metar("SPECI KLGA 061920Z 09/M04 A3012 RMK T00941039", now)[2] is False
    assert parse_metar("KLGA 061851Z 31008KT M02/M10 A3012 RMK AO2", now)[1] == 28


def test_settlement_rules():
    assert settlement_ok({"description": METAR_DESC}, "KLGA") == (True, "metar")
    assert not settlement_ok({"description": METAR_DESC}, "KORD")[0]
    changed = METAR_DESC.replace("begins with SPECI", "is SPECI")
    assert not settlement_ok({"description": changed}, "KLGA")[0]


def test_sizing_respects_polymarket_minimum(cfg):
    r = risk_mod.Risk(cfg, execution.load_state(cfg))
    assert r.size(0.56, 5, 100)[0] == (5.35, pytest.approx(2.996))
    assert r.size(0.46, 5, 100)[0][0] == 6.52
    cfg.POSITION_USD = 2.0
    assert r.size(0.50, 5, 100)[0] is None          # 5 shares = $2.50 > $2
    cfg.POSITION_USD = 3.0
    assert r.size(0.50, 5, 3)[0] is None            # not enough on the book


def test_risk_limits(cfg, tmp_path):
    st = execution.load_state(cfg)
    r = risk_mod.Risk(cfg, st)
    assert r.can_open(2.8, 40)[0]
    st["positions"] = {str(i): {"cost": 2.8, "opened": ""} for i in range(3)}
    assert "max 3 positions" in r.can_open(2.8, 40)[1]
    st["positions"] = {"a": {"cost": 7.0, "opened": ""}}
    assert "exposure" in r.can_open(2.8, 40)[1]
    st["positions"] = {}
    st["closed"] = [{"pnl": -4.5, "closed_at": risk_mod.utc_today()}]
    assert "daily loss" in r.can_open(2.8, 40)[1]
    st["closed"] = []
    (tmp_path / "STOP").touch()
    assert "kill switch" in r.can_open(2.8, 40)[1]


def _sig(edge=0.32):
    return {"key": "ev|60-61°F|no", "slug": "ev", "city": "nyc", "day": "2026-12-08", "bucket": "60-61°F",
            "side": "no", "token": "tokNO", "ask": 0.50, "bid": 0.49, "p_model": 0.84, "edge": edge,
            "tier": "strong", "mu": 57.0, "sigma": 2.4, "lead_h": 40, "nbm": "x", "models": "", "tick": 0.01,
            "min_size": 5, "ask_size": 100}


def test_paper_entry_take_profit_and_shadows(cfg, monkeypatch):
    app = main.App(cfg, "paper")
    sent = []
    monkeypatch.setattr(app.tg, "send", lambda t: sent.append(t))
    app.act([_sig()])
    pos = app.state["positions"]["ev|60-61°F|no"]
    assert pos["shares"] == 6 and pos["tp_price"] == 0.71          # +40% of ~$3.00
    assert app.state["paper_balance"] == pytest.approx(40 - 3.0 - 6 * 0.01 * 0.25)
    assert len(app.state["shadow"]) == 4                            # 0.08 / 0.12 / 0.20 / 0.30
    app.act([_sig()])                                               # same event: no second entry
    assert len(app.state["positions"]) == 1
    monkeypatch.setattr(execution, "market_result", lambda slug, tok: None)
    monkeypatch.setattr(execution, "book", lambda tok: Book(0.72, 0.73, 10, 5, 0.01))
    app.manage_all()
    assert not app.state["positions"]
    rec = app.state["closed"][0]
    assert rec["exit"] == "take_profit" and rec["pnl"] == pytest.approx(0.71 * 6 - pos["cost"])
    assert len(app.state["shadow_closed"]) == 4
    assert any("ENTRY" in t for t in sent) and any("TAKE_PROFIT" in t for t in sent)


def test_paper_resolution_loss_and_low_edge_not_traded(cfg, monkeypatch):
    app = main.App(cfg, "paper")
    monkeypatch.setattr(app.tg, "send", lambda t: None)
    app.act([_sig(edge=0.15)])                                      # below ENTRY_EDGE: shadow only
    assert not app.state["positions"] and len(app.state["shadow"]) == 2
    app.act([dict(_sig(), slug="ev2", key="ev2|x|no")])
    monkeypatch.setattr(execution, "market_result", lambda slug, tok: False)
    app.manage_all()
    assert app.state["closed"][0]["exit"] == "lost"
    assert app.state["closed"][0]["pnl"] == pytest.approx(-app.state["closed"][0]["cost"])


def test_live_gate(cfg, monkeypatch):
    st = execution.load_state(cfg)
    monkeypatch.setattr(execution, "geoblock", lambda: {"blocked": True, "country": "XX"})
    assert not execution.live_gate(cfg, st)[0]
    monkeypatch.setattr(execution, "geoblock", lambda: {"blocked": False})
    assert "incomplete" in execution.live_gate(cfg, st)[1]
    st["closed"] = [{"mode": "paper", "pnl": 0.5, "cost": 3} for _ in range(30)]
    assert execution.live_gate(cfg, st)[0]
    st["closed"] = [{"mode": "paper", "pnl": -0.5, "cost": 3} for _ in range(30)]
    assert "failed" in execution.live_gate(cfg, st)[1]


def test_telegram_only_obeys_owner():
    calls, logs = [], []
    t = Telegram("tok", "", logs.append)
    t._call = lambda method, payload, timeout=40: calls.append((method, payload)) or {"ok": True}
    t.on("status", lambda: "STATUS")
    t._handle({"message": {"chat": {"id": 42}, "text": "/start"}})
    assert "42" in calls[-1][1]["text"]                              # tells you your chat id
    t.chat_id = "42"
    t._handle({"message": {"chat": {"id": 42}, "text": "/status"}})
    assert calls[-1][1]["text"] == "STATUS"
    n = len(calls)
    t._handle({"message": {"chat": {"id": 99}, "text": "/status"}})
    assert len(calls) == n                                           # strangers ignored
